"""Учёт голосового времени, перенос дневной статистики и рассылка итогов Wrapped.

Сообщения учитывает обработчик в ``handlers.message_handler``.
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from io import BytesIO

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import get_settings
from utils.activity.helpers import is_application
from utils.channel_permissions import public_message_channel_ids
from utils.error_handler import command_error_handler, safe_send
from utils.role_reaction_data_manager import RoleReactionDataManager
from utils.time_utils import MOSCOW_TZ, moscow_today, split_interval_by_local_date
from utils.top_reactions_data_manager import TopReactionsDataManager
from utils.user_stats_data_manager import UserStatsDataManager
from utils.wrapped.builder import (
    PersonalWrapped,
    ServerWrapped,
    WrappedScope,
    build_personal_cards,
    build_personal_wrapped,
    build_server_wrapped,
)
from utils.wrapped.delivery import (
    DeliveryResult,
    PreparedWrapped,
    RecipientUnavailable,
    WrappedDelivery,
    WrappedPeriod,
)
from utils.wrapped.render import render_personal_card, render_server_card
from utils.wrapped.voice import member_is_active
from utils.wrapped_data_manager import MonthlySnapshot, WrappedDataManager

logger = logging.getLogger("bot.cogs.user_stats")

_PERSONAL_WRAPPED_GREETING = (
    "здарова, вот твои персональные итоги года в pd room. "
    "спасибо что ты с нами и будь счастлив в новом году!"
)


class UserStatsTracker(commands.Cog):
    """Трекинг голосовой активности и wrapped-сводки.

    Attributes:
        bot: Экземпляр бота.
        stats_manager: Менеджер статистики сообщений/голоса.
        reactions_manager: Менеджер лидерборда реакций (для wrapped).
        voice_sessions: Активные голосовые сессии {user_id: момент старта (UTC)}.
    """

    def __init__(self, bot: commands.Bot) -> None:
        self.bot: commands.Bot = bot
        self.stats_manager = UserStatsDataManager()
        self.reactions_manager = TopReactionsDataManager()
        self.voice_sessions: dict[int, datetime] = {}
        self._pending_voice: dict[tuple[int, date], int] = {}
        self._voice_lock = asyncio.Lock()
        self._scan_scheduled = False
        self.wrapped_delivery = WrappedDelivery()

        try:
            cfg = get_settings().user_stats
            self.periodic_voice_save.change_interval(seconds=cfg.voice_periodic_save)
            self.periodic_voice_save.start()
            self.daily_transfer.start()
            logger.info("Фоновые задачи UserStatsTracker запущены.")
        except Exception as e:
            logger.error(f"Не удалось запустить задачи UserStatsTracker: {e}", exc_info=True)

    async def cog_load(self) -> None:
        """Запускает доставку при загрузке кога в уже подключённого бота."""
        if self.bot.is_ready() and not self.wrapped_scheduler.is_running():
            self.wrapped_scheduler.start()

    async def cog_unload(self) -> None:
        """Останавливает задачи и сохраняет накопленный голос."""
        self.periodic_voice_save.cancel()
        self.daily_transfer.cancel()
        delivery_task = self.wrapped_scheduler.get_task()
        self.wrapped_scheduler.cancel()
        if delivery_task is not None:
            try:
                await delivery_task
            except asyncio.CancelledError:
                pass
        try:
            await self._flush_active(restart=False)
        except Exception as e:
            logger.warning(f"Не удалось финально сохранить голос при выгрузке: {e}")
        logger.info("Ког UserStatsTracker выгружен.")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Сканирует голосовые каналы при старте, чтобы продолжить учёт активных сессий."""
        if not self.wrapped_scheduler.is_running():
            self.wrapped_scheduler.start()
        if self._scan_scheduled:
            return
        self._scan_scheduled = True
        await self._scan_voice_channels()

    async def _scan_voice_channels(self) -> None:
        await self.bot.wait_until_ready()
        guild = self.bot.guilds[0] if self.bot.guilds else None
        if guild is None:
            return
        now = datetime.now(UTC)
        cfg = get_settings().user_stats
        async with self._voice_lock:
            for vc in guild.voice_channels:
                for member in vc.members:
                    if member.bot or is_application(member):
                        continue
                    if member_is_active(
                        member,
                        count_while_muted=cfg.count_while_muted,
                        min_humans=cfg.min_humans_in_channel,
                    ):
                        self.voice_sessions.setdefault(member.id, now)
        logger.info(f"Скан голоса при старте: {len(self.voice_sessions)} активных сессий.")

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Пересчитывает голосовую активность затронутых пользователей.

        Помимо самого ``member`` переоцениваем всех в каналах ``before`` и ``after`` —
        так ловим случай «остался один, когда сосед вышел» (его ивент тоже прилетает).
        """
        if member.bot or is_application(member):
            return

        affected: dict[int, discord.Member] = {}
        if not member.bot:
            affected[member.id] = member
        for channel in (before.channel, after.channel):
            if channel is None:
                continue
            for m in channel.members:
                if not m.bot and not is_application(m):
                    affected[m.id] = m

        async with self._voice_lock:
            now = datetime.now(UTC)
            for m in affected.values():
                await self._reevaluate(m, now)

    async def _reevaluate(self, member: discord.Member, now: datetime) -> None:
        """Открывает/закрывает сессию пользователя в зависимости от его активности."""
        cfg = get_settings().user_stats
        active = member_is_active(
            member,
            count_while_muted=cfg.count_while_muted,
            min_humans=cfg.min_humans_in_channel,
        )
        if active and member.id not in self.voice_sessions:
            self.voice_sessions[member.id] = now
        elif not active and member.id in self.voice_sessions:
            await self._close_session(member.id, now)

    def _queue_voice_interval(
        self,
        user_id: int,
        started_at: datetime,
        ended_at: datetime,
    ) -> None:
        """Фиксирует завершённый интервал до обращения к БД под ``_voice_lock``."""
        for target_date, seconds in split_interval_by_local_date(started_at, ended_at):
            key = (user_id, target_date)
            self._pending_voice[key] = self._pending_voice.get(key, 0) + seconds

    async def _flush_pending_voice(self) -> bool:
        """Повторяет только незаписанные интервалы под ``_voice_lock``."""
        for key, seconds in list(self._pending_voice.items()):
            user_id, target_date = key
            try:
                await self.stats_manager.add_voice_seconds(
                    user_id, seconds, target_date=target_date
                )
            except Exception:
                logger.exception(
                    "Не удалось сохранить голос %s за %s; интервал оставлен для повтора",
                    user_id,
                    target_date,
                )
                return False
            del self._pending_voice[key]
        return True

    async def _close_session(self, user_id: int, now: datetime) -> None:
        """Закрывает сессию и пишет накопленные секунды в БД (если в допустимом диапазоне)."""
        start = self.voice_sessions.pop(user_id, None)
        if start is None:
            return
        cfg = get_settings().user_stats
        elapsed = int((now - start).total_seconds())
        if cfg.voice_min_record <= elapsed < cfg.voice_max_record:
            self._queue_voice_interval(user_id, start, now)
        elif elapsed >= cfg.voice_max_record:
            logger.warning(f"Аномально длинная голосовая сессия {user_id} ({elapsed}s) — пропуск.")
        await self._flush_pending_voice()

    async def _flush_active(self, *, restart: bool) -> bool:
        """Сбрасывает накопленное время активных сессий в БД.

        Args:
            restart: Если True, сессия остаётся открытой с новым стартом (периодический
                флаш). Если False, сессии закрываются (выгрузка кога).
        """
        async with self._voice_lock:
            await self._flush_active_locked(restart=restart)
            return await self._flush_pending_voice()

    async def _flush_active_locked(self, *, restart: bool) -> None:
        """Сохраняет голосовые сессии; вызывается только под ``_voice_lock``."""
        if not self.voice_sessions:
            return
        now = datetime.now(UTC)
        cfg = get_settings().user_stats
        guild = self.bot.guilds[0] if self.bot.guilds else None

        for user_id, start in list(self.voice_sessions.items()):
            elapsed = int((now - start).total_seconds())
            if cfg.voice_min_record <= elapsed < cfg.voice_max_record:
                self._queue_voice_interval(user_id, start, now)
            elif elapsed >= cfg.voice_max_record:
                logger.warning(f"Аномальная сессия {user_id} ({elapsed}s) при флаше — сброс.")
                self.voice_sessions.pop(user_id, None)
                continue

            if not restart:
                self.voice_sessions.pop(user_id, None)
                continue

            member = guild.get_member(user_id) if guild else None
            still_active = member is not None and member_is_active(
                member,
                count_while_muted=cfg.count_while_muted,
                min_humans=cfg.min_humans_in_channel,
            )
            if still_active:
                self.voice_sessions[user_id] = now
            else:
                self.voice_sessions.pop(user_id, None)

    @tasks.loop(seconds=300)
    async def periodic_voice_save(self) -> None:
        """Периодически сохраняет накопленное голосовое время активных сессий."""
        try:
            await self._flush_active(restart=True)
        except Exception as e:
            logger.error(f"Ошибка periodic_voice_save: {e}", exc_info=True)

    @periodic_voice_save.before_loop
    async def _before_voice_save(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(time=time(hour=21, minute=0, tzinfo=UTC))  # 00:00 МСК
    async def daily_transfer(self) -> None:
        """В полночь по МСК флашит голос и переносит накопившиеся дневные данные."""
        try:
            if not await self._flush_active(restart=True):
                return
            today = moscow_today()
            yesterday = today - timedelta(days=1)
            pending_dates = await self.stats_manager.get_pending_daily_dates(today)
            for target_date in sorted({yesterday, *pending_dates}):
                transferred = await self.stats_manager.transfer_daily_to_monthly(target_date)
                if not transferred:
                    logger.error("Не удалось перенести user-stats за %s", target_date.isoformat())
        except Exception as e:
            logger.error(f"Ошибка daily_transfer: {e}", exc_info=True)

    @daily_transfer.before_loop
    async def _before_daily_transfer(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=5)
    async def wrapped_scheduler(self) -> None:
        """Продолжает доставку наступивших после активации периодов независимо друг от друга."""
        try:
            periods = await self.wrapped_delivery.due_periods(get_settings().user_stats.schedule)
        except Exception:
            logger.exception("Доставка Wrapped заблокирована: не удалось прочитать журнал")
            return
        outcomes = await asyncio.gather(
            *(self._deliver_wrapped_period(period) for period in periods), return_exceptions=True
        )
        for period, outcome in zip(periods, outcomes, strict=True):
            if isinstance(outcome, Exception):
                logger.error(
                    "Ошибка доставки Wrapped %s; другие направления продолжают работу",
                    period.key,
                    exc_info=(type(outcome), outcome, outcome.__traceback__),
                )

    async def _deliver_wrapped_period(self, period: WrappedPeriod) -> None:
        if period.kind == "personal":
            await self._broadcast_personal_wrapped(period.year)
        else:
            await self._post_server_wrapped(period.kind, period.year, period.month)

    @wrapped_scheduler.before_loop
    async def _before_wrapped(self) -> None:
        await self.bot.wait_until_ready()

    def _footnote(self) -> str | None:
        data_since = get_settings().user_stats.data_since
        if data_since:
            return f"PD Bot · данные собираются с {data_since}"
        return "PD Bot"

    def _name_resolver(self, guild: discord.Guild) -> Callable[[int], str]:
        def resolve(user_id: int) -> str:
            member = guild.get_member(user_id)
            return member.display_name if member else f"ID {user_id}"

        return resolve

    async def _fetch_avatar(
        self,
        user: discord.abc.User | None,
        *,
        session: aiohttp.ClientSession | None = None,
    ) -> bytes | None:
        """Загружает PNG аватара пользователя (None при ошибке)."""
        if user is None:
            return None
        if session is None:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as owned:
                return await self._fetch_avatar(user, session=owned)
        try:
            url = str(user.display_avatar.replace(size=128, format="png").url)
            async with session.get(url) as resp:
                if resp.status == 200:
                    return await resp.read()
        except Exception as e:
            logger.debug(f"Не удалось загрузить аватар {getattr(user, 'id', '?')}: {e}")
        return None

    async def _fetch_avatars(self, user_ids: list[int], guild: discord.Guild) -> dict[int, bytes]:
        """Загружает аватары для набора пользователей одной сессией."""
        result: dict[int, bytes] = {}
        members = [(uid, guild.get_member(uid)) for uid in user_ids]
        members = [(uid, m) for uid, m in members if m is not None]
        if not members:
            return result

        async def fetch_one(
            uid: int,
            member: discord.Member,
            session: aiohttp.ClientSession,
        ) -> tuple[int, bytes] | None:
            try:
                url = str(member.display_avatar.replace(size=128, format="png").url)
                async with session.get(url) as resp:
                    if resp.status == 200:
                        return uid, await resp.read()
            except Exception as e:
                logger.debug(f"avatar fetch {uid}: {e}")
            return None

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                responses = await asyncio.gather(
                    *(fetch_one(uid, member, session) for uid, member in members)
                )
                result.update(response for response in responses if response is not None)
        except Exception as e:
            logger.debug(f"Ошибка сессии загрузки аватаров: {e}")
        return result

    def _report_channel(self) -> discord.TextChannel | None:
        channel_id = get_settings().channels.activity_reports
        channel = self.bot.get_channel(channel_id)
        if isinstance(channel, discord.TextChannel):
            return channel
        logger.error(f"Канал для wrapped (ID: {channel_id}) не найден или не текстовый.")
        return None

    async def _server_summary(
        self, scope: WrappedScope, year: int, month: int | None
    ) -> ServerWrapped:
        settings = get_settings()
        guild = self.bot.guilds[0] if self.bot.guilds else None
        excluded = set(settings.top_reactions.ignored_message_ids)
        if guild and settings.top_reactions.ignore_role_reaction_message:
            info = await RoleReactionDataManager().get_message_info(guild.id, strict=True)
            if info:
                excluded.add(info[1])
        bot_ids = (
            {member.id for member in guild.members if member.bot}
            if guild and settings.top_reactions.ignore_bots
            else set()
        )
        return await build_server_wrapped(
            scope=scope,
            year=year,
            month=month,
            reactions_mgr=self.reactions_manager,
            top_limit=settings.user_stats.top_limit,
            data_since=settings.user_stats.data_since,
            allowed_channel_ids=public_message_channel_ids(guild),
            excluded_message_ids=excluded,
            excluded_user_ids=bot_ids,
            ignore_self_reactions=settings.top_reactions.ignore_self_reactions,
            guild_id=guild.id if guild else None,
        )

    async def _render_summary(self, summary: ServerWrapped) -> bytes:
        guild = self.bot.guilds[0] if self.bot.guilds else None
        names = self._name_resolver(guild) if guild else (lambda uid: f"ID {uid}")
        avatars = {}
        if guild:
            ids = sorted(
                {n.user_id for n in summary.nominations if n.user_id is not None}
                | {row.user_id for row in summary.top_messages[:5]}
                | {row.user_id for row in summary.top_voice[:5]}
            )
            avatars = await self._fetch_avatars(ids, guild)
        return await asyncio.to_thread(render_server_card, summary, names, avatars)

    async def _render_server(self, scope: WrappedScope, year: int, month: int | None) -> bytes:
        summary = await self._server_summary(scope, year, month)
        return await self._render_summary(summary)

    async def _post_server_wrapped(
        self, scope: WrappedScope, year: int, month: int | None
    ) -> DeliveryResult:
        async def destination() -> discord.TextChannel:
            channel = self._report_channel()
            if channel is None:
                raise RuntimeError("Канал Wrapped недоступен")
            return channel

        async def prepare() -> PreparedWrapped:
            summary = await self._server_summary(scope, year, month)
            png = await self._render_summary(summary)
            view = discord.ui.View()
            if summary.message_url:
                view.add_item(
                    discord.ui.Button(
                        label="Сообщение месяца" if scope == "monthly" else "Сообщение года",
                        url=summary.message_url,
                    )
                )
            caption = (
                "🎉 Итоги месяца в PD Room" if scope == "monthly" else "🎉 Итоги года в PD Room"
            )
            return PreparedWrapped(png, caption, view if view.children else None)

        if self.bot.user is None:
            raise RuntimeError("Discord ещё не предоставил пользователя бота")
        return await self.wrapped_delivery.deliver(
            WrappedPeriod(kind=scope, year=year, month=month),
            bot_id=self.bot.user.id,
            destination=destination,
            prepare=prepare,
        )

    async def _broadcast_personal_wrapped(self, year: int) -> None:
        """Продолжает сохранённую персональную рассылку, не повторяя доставленные карточки."""
        guild = self.bot.guilds[0] if self.bot.guilds else None
        if guild is None:
            raise RuntimeError("Сервер персонального Wrapped ещё недоступен")
        if self.bot.user is None:
            raise RuntimeError("Discord ещё не предоставил пользователя бота")
        cfg = get_settings().user_stats

        snapshot: MonthlySnapshot | None = None

        async def discover() -> list[int]:
            nonlocal snapshot
            snapshot = await WrappedDataManager().get_year(year)
            return [
                uid
                for uid, totals in snapshot.users.items()
                if totals.messages > 0 or totals.voice_seconds > 0
            ]

        active_ids = await self.wrapped_delivery.personal_recipients(year, discover)
        if not active_ids:
            return

        # При возобновлении уже доставленные карточки тоже участвуют в расчёте редкости.
        member_ids = {
            uid
            for uid in active_ids
            if (member := guild.get_member(uid)) is not None and not member.bot
        }
        cards: dict[int, PersonalWrapped] | None = None
        sent = 0
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            for user_id in active_ids:

                async def destination(uid: int = user_id) -> discord.DMChannel:
                    member = guild.get_member(uid)
                    if member is None or member.bot:
                        raise RecipientUnavailable()
                    return await member.create_dm()

                async def prepare(uid: int = user_id) -> PreparedWrapped:
                    nonlocal cards
                    member = guild.get_member(uid)
                    if member is None or member.bot or uid not in member_ids:
                        raise RecipientUnavailable()
                    if cards is None:
                        cards = await build_personal_cards(
                            year=year,
                            reactions_mgr=self.reactions_manager,
                            member_ids=member_ids,
                            snapshot=snapshot,
                            footnote=self._footnote(),
                            data_since=cfg.data_since,
                        )
                    avatar = await self._fetch_avatar(member, session=session)
                    png = await asyncio.to_thread(
                        render_personal_card, cards[uid], member.display_name, avatar
                    )
                    return PreparedWrapped(png, _PERSONAL_WRAPPED_GREETING)

                try:
                    result = await self.wrapped_delivery.deliver(
                        WrappedPeriod(kind="personal", year=year),
                        recipient_id=user_id,
                        bot_id=self.bot.user.id,
                        destination=destination,
                        prepare=prepare,
                    )
                    sent += result == DeliveryResult.SENT
                except Exception:
                    logger.exception("Ошибка доставки персонального Wrapped %s/%s", year, user_id)
                await asyncio.sleep(cfg.dm_send_delay)
        logger.info(f"Персональный wrapped разослан: {sent} из {len(active_ids)} активных.")

    @commands.hybrid_command(  # type: ignore[arg-type]
        name="wrapped", description="[Админ] Персональный итог года (картинкой)."
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.describe(
        user="Чей wrapped показать (по умолчанию — ваш).",
        year="Год (по умолчанию — текущий).",
    )
    @command_error_handler
    async def wrapped_command(
        self,
        ctx: commands.Context,
        user: discord.Member | None = None,
        year: int | None = None,
    ) -> None:
        """Собирает и отправляет персональную годовую карточку wrapped."""
        target = user or ctx.author
        target_year = year or datetime.now(MOSCOW_TZ).year
        await ctx.defer()

        personal = await build_personal_wrapped(
            user_id=target.id,
            member_ids={m.id for m in ctx.guild.members if not m.bot} if ctx.guild else None,
            year=target_year,
            reactions_mgr=self.reactions_manager,
            footnote=self._footnote(),
            data_since=get_settings().user_stats.data_since,
        )
        display_name = getattr(target, "display_name", str(target))
        avatar = await self._fetch_avatar(target)
        png = await asyncio.to_thread(render_personal_card, personal, display_name, avatar)
        file = discord.File(BytesIO(png), filename="my_wrapped.png")
        await ctx.send(file=file)

    @commands.hybrid_command(  # type: ignore[arg-type]
        name="topstats", description="[Админ] Серверные итоги активности (картинкой)."
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.describe(period="Период: month (текущий месяц) или year (текущий год).")
    @app_commands.choices(
        period=[
            app_commands.Choice(name="Месяц", value="month"),
            app_commands.Choice(name="Год", value="year"),
        ]
    )
    @command_error_handler
    async def topstats_command(self, ctx: commands.Context, period: str = "month") -> None:
        """Серверная wrapped-сводка за текущий месяц или год."""
        await ctx.defer()
        today = datetime.now(MOSCOW_TZ).date()
        if period == "year":
            png = await self._render_server("yearly", today.year, None)
        else:
            png = await self._render_server("monthly", today.year, today.month)
        file = discord.File(BytesIO(png), filename="topstats.png")
        await ctx.send(file=file)

    @commands.hybrid_command(  # type: ignore[arg-type]
        name="wrapped_monthly", description="[Админ] Опубликовать месячный серверный wrapped."
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.describe(year="Год.", month="Месяц (1-12).")
    @command_error_handler
    async def wrapped_monthly_command(self, ctx: commands.Context, year: int, month: int) -> None:
        """Ручной запуск месячного серверного wrapped."""
        if not 1 <= month <= 12:
            await safe_send(ctx, "Месяц должен быть от 1 до 12.", ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        result = await self._post_server_wrapped("monthly", year, month)
        confirmation = "Не удалось (проверьте канал в логах)."
        if result == DeliveryResult.SENT:
            confirmation = "Месячный wrapped опубликован."
        elif result == DeliveryResult.ALREADY_SENT:
            confirmation = "Месячный wrapped уже опубликован; повтор не отправлен."
        await safe_send(
            ctx,
            confirmation,
            ephemeral=True,
        )

    @commands.hybrid_command(  # type: ignore[arg-type]
        name="wrapped_yearly", description="[Админ] Опубликовать годовой серверный wrapped."
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.describe(year="Год.")
    @command_error_handler
    async def wrapped_yearly_command(self, ctx: commands.Context, year: int) -> None:
        """Ручной запуск годового серверного wrapped."""
        await ctx.defer(ephemeral=True)
        result = await self._post_server_wrapped("yearly", year, None)
        confirmation = "Не удалось (проверьте канал в логах)."
        if result == DeliveryResult.SENT:
            confirmation = "Годовой wrapped опубликован."
        elif result == DeliveryResult.ALREADY_SENT:
            confirmation = "Годовой wrapped уже опубликован; повтор не отправлен."
        await safe_send(
            ctx,
            confirmation,
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    """Загружает ког UserStatsTracker в бота."""
    await bot.add_cog(UserStatsTracker(bot))
    logger.info("Ког UserStatsTracker успешно загружен.")
