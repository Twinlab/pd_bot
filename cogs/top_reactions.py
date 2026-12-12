"""Рейтинги сообщений и авторов по реакциям, ежемесячный отчёт сервера.

На каждом сообщении учитываются уникальные участники независимо от числа их реакций.
"""

import logging
from datetime import UTC, datetime, time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import get_settings
from utils.channel_permissions import public_message_channel_ids
from utils.error_handler import command_error_handler, safe_send_error
from utils.role_reaction_data_manager import RoleReactionDataManager
from utils.time_utils import MOSCOW_TZ
from utils.top_reactions_data_manager import PeriodType, TopReactionsDataManager
from utils.ui.top_reactions import (
    LeaderboardKind,
    TopReactionsView,
    leaderboard_view,
    monthly_report_view,
)

logger = logging.getLogger("bot.cogs.top_reactions")


class TopReactionsCog(commands.Cog):
    """Слушает события реакций и показывает лидерборд."""

    cog_name = "TopReactions"

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        settings = get_settings()
        self.manager = TopReactionsDataManager(
            content_preview_length=settings.top_reactions.content_preview_length
        )
        self.role_reaction_manager = RoleReactionDataManager()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Запускает ежемесячный отчёт только после готовности Discord-клиента."""
        if not self.monthly_report.is_running():
            self.monthly_report.start()
            logger.info("TopReactions monthly_report фоновая задача запущена.")

    async def cog_unload(self) -> None:
        try:
            self.monthly_report.cancel()
        except Exception as e:
            logger.warning(f"Ошибка при остановке monthly_report: {e}")
        logger.info(f"Ког {self.__class__.__name__} выгружен.")

    async def _build_excluded_message_ids(self, guild: discord.Guild | None) -> set[int]:
        """Учитывает ручные исключения и текущее сообщение с кнопками ролей."""
        settings = get_settings()
        excluded: set[int] = set(settings.top_reactions.ignored_message_ids)

        if settings.top_reactions.ignore_role_reaction_message and guild is not None:
            try:
                info = await self.role_reaction_manager.get_message_info(guild.id)
            except Exception as e:
                logger.warning(f"Не удалось получить id сообщения role-реакций: {e}")
                info = None
            if info is not None:
                _, role_msg_id = info
                excluded.add(role_msg_id)

        return excluded

    def _bot_user_ids(self, guild: discord.Guild | None) -> set[int]:
        """Исключает ботов и как авторов, и как поставивших реакции."""
        if guild is None or not get_settings().top_reactions.ignore_bots:
            return set()
        return {member.id for member in guild.members if member.bot}

    async def _backfill_message(self, message: discord.Message) -> None:
        """Для нового сообщения учитывает все уже поставленные реакции."""
        await self.manager.upsert_message(
            message_id=message.id,
            channel_id=message.channel.id,
            author_id=message.author.id,
            content=message.content or "",
            jump_url=message.jump_url,
            posted_at=message.created_at,
        )

        bot_id = self.bot.user.id if self.bot.user else 0
        reactors: list[tuple[int, str]] = []

        for reaction in message.reactions:
            emoji_str = str(reaction.emoji)
            try:
                async for user in reaction.users():
                    if user.id == bot_id:
                        continue
                    reactors.append((user.id, emoji_str))
            except discord.HTTPException as e:
                logger.warning(
                    f"Не удалось получить пользователей для реакции {emoji_str} "
                    f"на сообщении {message.id}: {e}"
                )

        if reactors:
            await self.manager.add_reactors_bulk(message_id=message.id, reactors=reactors)

    async def _ensure_message_known(
        self, channel_id: int, message_id: int
    ) -> discord.Message | None:
        """Возвращает сообщение только при первой успешной загрузке вместе с реакциями."""
        if await self.manager.message_exists(message_id):
            return None

        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException:
                return None

        if not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            return None

        try:
            message = await channel.fetch_message(message_id)
        except (discord.NotFound, discord.Forbidden):
            return None
        except discord.HTTPException as e:
            logger.warning(f"fetch_message {message_id} упал: {e}")
            return None

        await self._backfill_message(message)
        return message

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """Регистрирует новую реакцию. Подгружает сообщение, если оно неизвестно."""
        bot_id = self.bot.user.id if self.bot.user else 0
        if payload.user_id == bot_id:
            return

        emoji_str = str(payload.emoji)

        # При первой загрузке сообщения учитываются и уже поставленные реакции.
        fetched = await self._ensure_message_known(payload.channel_id, payload.message_id)
        if fetched is not None:
            return

        await self.manager.add_reactor(
            message_id=payload.message_id, user_id=payload.user_id, emoji=emoji_str
        )

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        """Удаляет конкретную запись (user, emoji) для сообщения."""
        bot_id = self.bot.user.id if self.bot.user else 0
        if payload.user_id == bot_id:
            return

        await self.manager.remove_reactor(
            message_id=payload.message_id,
            user_id=payload.user_id,
            emoji=str(payload.emoji),
        )

    @commands.Cog.listener()
    async def on_raw_reaction_clear(self, payload: discord.RawReactionClearEvent) -> None:
        """Все реакции сброшены — чистим всех реакторов сообщения."""
        await self.manager.remove_all_reactors_for_message(payload.message_id)

    @commands.Cog.listener()
    async def on_raw_reaction_clear_emoji(
        self, payload: discord.RawReactionClearEmojiEvent
    ) -> None:
        """Все реакции конкретным эмодзи сброшены — чистим их для сообщения."""
        await self.manager.remove_emoji_for_message(payload.message_id, str(payload.emoji))

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """Сообщение удалено — помечаем в БД (jump_url работать не будет)."""
        await self.manager.mark_deleted(payload.message_id)

    async def _show_leaderboard(
        self,
        ctx: commands.Context,
        *,
        kind: LeaderboardKind,
        month: int | None,
        year: int | None,
        all_time: bool,
    ) -> None:
        if getattr(ctx, "interaction", None) is not None:
            await ctx.defer()

        if month is not None and not 1 <= month <= 12:
            await safe_send_error(ctx, "Месяц должен быть от 1 до 12.")
            return
        if year is not None and not 2000 <= year <= 2100:
            await safe_send_error(ctx, "Год должен быть в диапазоне 2000–2100.")
            return

        period: PeriodType = "all" if all_time else "month"
        if all_time:
            month = year = None

        cfg = get_settings().top_reactions
        excluded = await self._build_excluded_message_ids(ctx.guild)
        query = self.manager.get_leaderboard if kind == "messages" else self.manager.get_top_authors
        entries = await query(
            period=period,
            limit=cfg.all_time_top,
            year=year,
            month=month,
            allowed_channel_ids=public_message_channel_ids(ctx.guild)
            if kind == "messages"
            else None,
            excluded_message_ids=excluded,
            excluded_user_ids=self._bot_user_ids(ctx.guild),
            ignore_self_reactions=cfg.ignore_self_reactions,
        )
        view = leaderboard_view(
            entries,
            kind=kind,
            period=period,
            guild=ctx.guild,
            invoker_id=ctx.author.id,
            year=year,
            month=month,
        )
        message = await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())
        if isinstance(view, TopReactionsView):
            view.message = message

    @commands.hybrid_command(
        name="topreactions",
        description="Топ сообщений по числу уникальных реакторов (тест-режим, только для админов)",
    )
    @app_commands.describe(
        month="Месяц 1–12. Без значения — текущий (если не выбран all_time)",
        year="Год (например, 2025). Без значения — текущий",
        all_time="Показать топ за всё время (игнорирует month/year)",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @commands.has_permissions(administrator=True)
    @command_error_handler
    async def top_reactions(
        self,
        ctx: commands.Context,
        month: int | None = None,
        year: int | None = None,
        all_time: bool = False,
    ) -> None:
        """Показывает лидерборд сообщений по числу уникальных реакторов.

        Логика выбора периода:
            * без аргументов → текущий месяц;
            * только ``month`` → этот месяц текущего года;
            * только ``year`` → весь указанный год;
            * ``month`` + ``year`` → конкретный месяц;
            * ``all_time=True`` → за всё время (поверх month/year).
        """
        await self._show_leaderboard(
            ctx, kind="messages", month=month, year=year, all_time=all_time
        )

    @commands.hybrid_command(
        name="topauthors",
        description="Топ авторов по сумме реакций на их сообщения (тест-режим, только для админов)",
    )
    @app_commands.describe(
        month="Месяц 1–12. Без значения — текущий (если не выбран all_time)",
        year="Год (например, 2025). Без значения — текущий",
        all_time="Показать топ за всё время (игнорирует month/year)",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @commands.has_permissions(administrator=True)
    @command_error_handler
    async def top_authors(
        self,
        ctx: commands.Context,
        month: int | None = None,
        year: int | None = None,
        all_time: bool = False,
    ) -> None:
        """Показывает лидерборд авторов по суммарным уникальным реакторам.

        Метрика — сумма уникальных реакторов по всем сообщениям автора
        в выбранном диапазоне (см. ``TopReactionsDataManager.get_top_authors``).
        Период разбирается так же, как у /topreactions.
        """
        await self._show_leaderboard(ctx, kind="authors", month=month, year=year, all_time=all_time)

    @tasks.loop(time=time(hour=9, minute=1, tzinfo=UTC))  # 12:01 МСК (после отчёта по играм)
    async def monthly_report(self) -> None:
        """Первого числа в 12:01 МСК отправляет рейтинг за предыдущий месяц."""
        try:
            today = datetime.now(MOSCOW_TZ).date()
            if today.day != 1:
                logger.debug(f"monthly_report: сегодня {today.isoformat()} (не 1-е), пропускаем.")
                return

            if today.month == 1:
                prev_year, prev_month = today.year - 1, 12
            else:
                prev_year, prev_month = today.year, today.month - 1

            logger.info(
                f"monthly_report: запуск автоматического отчёта за {prev_year}-{prev_month:02d}."
            )
            await self._send_monthly_top_messages_report(prev_year, prev_month)
        except Exception as e:
            logger.error(f"monthly_report: критическая ошибка: {e}", exc_info=True)

    async def _send_monthly_top_messages_report(self, year: int, month: int) -> bool:
        """Публикует первую страницу рейтинга, если канал доступен и есть результаты."""
        settings = get_settings()
        channel_id = settings.channels.activity_reports
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException as e:
                logger.error(f"monthly_report: канал {channel_id} недоступен: {e}")
                return False

        if not isinstance(channel, discord.TextChannel):
            logger.error(f"monthly_report: канал {channel_id} не TextChannel, отчёт не отправлен.")
            return False

        guild = channel.guild
        excluded = await self._build_excluded_message_ids(guild)

        entries = await self.manager.get_leaderboard(
            period="month",
            limit=settings.top_reactions.live_top,
            year=year,
            month=month,
            allowed_channel_ids=public_message_channel_ids(guild),
            excluded_message_ids=excluded,
            excluded_user_ids=self._bot_user_ids(guild),
            ignore_self_reactions=settings.top_reactions.ignore_self_reactions,
        )

        if not entries:
            logger.info(
                f"monthly_report: за {year}-{month:02d} нет сообщений с реакциями, "
                "отчёт не отправлен."
            )
            return False

        report_view = monthly_report_view(
            entries,
            guild=guild,
            per_page=settings.top_reactions.per_page,
            year=year,
            month=month,
        )
        try:
            await channel.send(view=report_view, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            logger.error(f"monthly_report: не удалось отправить отчёт: {e}")
            return False

        logger.info(
            f"monthly_report: отчёт за {year}-{month:02d} опубликован (позиций: {len(entries)})."
        )
        return True

    async def cog_command_error(self, ctx: commands.Context, error: Exception) -> None:
        """Объясняет отказ в доступе, прочие ошибки передаёт глобальному обработчику."""
        if isinstance(error, commands.MissingPermissions):
            await safe_send_error(
                ctx,
                "Команда сейчас в тест-режиме и доступна только администраторам сервера.",
            )
            return
        raise error


async def setup(bot: commands.Bot) -> None:
    """Регистрирует TopReactionsCog."""
    await bot.add_cog(TopReactionsCog(bot))
    logger.info("Ког TopReactionsCog успешно загружен.")
