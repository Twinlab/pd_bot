"""Учёт игрового времени, статистика участников и отчёты за день и месяц."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import get_settings
from utils.activity.helpers import is_application
from utils.activity.pending import flush_pending
from utils.activity.reports import (
    MONTH_NAMES_RU,
    run_automatic_daily_report,
    run_automatic_monthly_report,
    send_daily_report,
    send_monthly_report,
)
from utils.activity.views import ActivityView
from utils.activity_data_manager import ActivityDataManager
from utils.error_handler import command_error_handler, safe_send, safe_send_error
from utils.scheduled_delivery import ScheduledDelivery
from utils.time_utils import (
    MOSCOW_TZ,
    moscow_today,
    session_checkpoint,
    split_interval_by_local_date,
)

logger: logging.Logger = logging.getLogger("bot.cogs.activity")


@dataclass(slots=True)
class _GameSession:
    """Игра, начало ещё не учтённого интервала и признак прохождения порога."""

    game: str
    cursor: datetime
    qualified: bool = False


def _playing_game(member: discord.Member) -> str | None:
    return next(
        (a.name for a in member.activities if a.type == discord.ActivityType.playing and a.name),
        None,
    )


class ActivityTracker(commands.Cog):
    """Отслеживает активные игры и публикует отчёты за день и месяц."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot: commands.Bot = bot
        self.data_manager: ActivityDataManager = ActivityDataManager()
        self.report_delivery = ScheduledDelivery(Path("data/activity_delivery.json"))
        logger.info("Инициализация ActivityDataManager завершена.")

        self.current_activities: dict[int, _GameSession] = {}
        self._pending_activity: dict[tuple[int, str, date], int] = {}
        self._activity_lock = asyncio.Lock()
        self._disconnected_at: datetime | None = None
        self._guild_unavailable = False

        try:
            # Настройки могут измениться между импортом модуля и загрузкой кога.
            periodic_save_seconds = get_settings().timeouts.activity_periodic_save
            self.periodic_save.change_interval(seconds=periodic_save_seconds)
            self.periodic_save.start()
            self.daily_report.start()
            self.monthly_report.start()
            logger.info(
                "Фоновые задачи ActivityTracker запущены (periodic_save=%ss).",
                periodic_save_seconds,
            )
        except Exception as e:
            logger.error(f"Не удалось запустить фоновые задачи ActivityTracker: {e}", exc_info=True)

    async def cog_load(self) -> None:
        """При перезагрузке расширения восстанавливает сессии из готового кэша."""
        if self.bot.is_ready():
            await self.scan_all_users_activity()

    @property
    def reports_ready(self) -> bool:
        """Можно ли зафиксировать отчёт без пропуска неподтверждённых интервалов."""
        guild = self.bot.guilds[0] if self.bot.guilds else None
        if (
            not self.bot.is_ready()
            or guild is None
            or guild.unavailable is True
            or self._disconnected_at is not None
            or self._guild_unavailable
            or self._pending_activity
        ):
            return False
        # Запись, начатая до полуночи, может завершиться уже завтра. У зачтённых
        # сессий дробный остаток меньше секунды относится к следующему дню.
        midnight = datetime.combine(moscow_today(), time.min, tzinfo=MOSCOW_TZ)
        last_second = midnight - timedelta(seconds=1)
        return not any(
            session.cursor <= last_second if session.qualified else session.cursor < midnight
            for session in self.current_activities.values()
        )

    @commands.Cog.listener()
    async def on_disconnect(self) -> None:
        """Фиксирует начало разрыва один раз за все попытки переподключения."""
        now = datetime.now(UTC)
        async with self._activity_lock:
            if self._disconnected_at is None:
                self._disconnected_at = now

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """При новой сессии Gateway сверяет игры с актуальным снимком сервера."""
        await self.scan_all_users_activity()

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        """После повтора событий продолжает только непрерывно подтверждённые игры."""
        await self.scan_all_users_activity(resumed=True)

    @commands.Cog.listener()
    async def on_guild_unavailable(self, guild: discord.Guild) -> None:
        """Закрывает известные интервалы до потери доступа к серверу."""
        now = datetime.now(UTC)
        async with self._activity_lock:
            self._guild_unavailable = True
            for uid in list(self.current_activities):
                self._checkpoint(uid, self._disconnected_at or now, close=True)
            await self._flush_pending_activity()

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild) -> None:
        """Восстанавливает учёт после временной недоступности сервера без нового READY."""
        await self.scan_all_users_activity(guild_returned=True)

    async def scan_all_users_activity(
        self, *, resumed: bool = False, guild_returned: bool = False
    ) -> None:
        """Сверяет игровые сессии с кэшем Discord после подключения."""
        await self.bot.wait_until_ready()
        now = datetime.now(UTC)
        try:
            # Статусы могут измениться, пока предыдущая запись ждёт SQLite.
            guild = self.bot.guilds[0] if self.bot.guilds else None
            available = guild is not None and guild.unavailable is not True
            games = {
                member.id: game
                for member in (guild.members if available and guild else [])
                if not member.bot and not is_application(member) and (game := _playing_game(member))
            }
        except Exception:
            logger.exception("Ошибка при сканировании активности пользователей")
            return

        async with self._activity_lock:
            cutoff = self._disconnected_at
            # GUILD_CREATE бывает и при первом входе. Проверка и применение снимка
            # под одной блокировкой не позволяют затереть новую отсечку disconnect.
            if guild_returned and (not self._guild_unavailable or cutoff is not None):
                return
            self._disconnected_at = None
            self._guild_unavailable = not available
            for uid, session in list(self.current_activities.items()):
                if (resumed or cutoff is None) and games.get(uid) == session.game:
                    continue
                if cutoff is not None:
                    self._checkpoint(uid, cutoff, close=True)
                else:
                    # Без события выхода или отсечки время завершения игры неизвестно.
                    del self.current_activities[uid]
            for uid, game in games.items():
                self.current_activities.setdefault(uid, _GameSession(game, now))
            await self._flush_pending_activity()
        logger.info("Сканирование завершено. Обнаружено %s активных игровых сессий.", len(games))

    async def cog_unload(self) -> None:
        """
        Выполняется при выгрузке кога, останавливает фоновые задачи.

        Останавливает все фоновые задачи (daily_report, monthly_report, periodic_save)
        и выполняет финальное сохранение текущих данных об активности перед выгрузкой.
        """
        self.daily_report.cancel()
        self.monthly_report.cancel()
        self.periodic_save.cancel()
        logger.info("Фоновые задачи ActivityTracker остановлены.")
        try:
            logger.info("Попытка финального сохранения активности перед выгрузкой...")
            await self.update_current_activities(final_save=True)
            if self._pending_activity:
                logger.warning(
                    "При выгрузке остались несохранённые игровые интервалы: %s",
                    len(self._pending_activity),
                )
            else:
                logger.info("Финальное сохранение активности завершено.")
        except RuntimeError as e:
            logger.warning(
                "Не удалось выполнить финальное сохранение активности "
                f"(возможно, цикл событий остановлен): {e}"
            )
        except Exception as e:
            logger.error(
                f"Ошибка при финальном сохранении активности во время выгрузки: {e}", exc_info=True
            )
        logger.info("Ког ActivityTracker выгружен.")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """Закрывает игру при выходе с сервера даже без события смены статуса."""
        if member.bot:
            return

        now = datetime.now(UTC)
        async with self._activity_lock:
            self._checkpoint(member.id, self._disconnected_at or now, close=True)
            await self._flush_pending_activity()

    def _checkpoint(self, uid: int, now: datetime, *, close: bool) -> None:
        """Под блокировкой переводит целые секунды в очередь без повторного начисления."""
        session = self.current_activities.get(uid)
        if session is None:
            return

        limits = get_settings().timeouts
        end = session_checkpoint(
            session.cursor,
            now,
            minimum=limits.activity_min_record,
            maximum=limits.activity_max_record,
            qualified=session.qualified,
        )
        if end is None:
            logger.warning(
                "Аномальный игровой интервал %s (%s): %s", uid, session.game, now - session.cursor
            )
            if now < session.cursor and not close:
                self.current_activities[uid] = _GameSession(session.game, now)
                return
            close = True
        elif end > session.cursor:
            self._queue_activity_interval(uid, session.game, session.cursor, end)
            session.cursor = end
            session.qualified = True

        if close:
            self.current_activities.pop(uid, None)

    def _queue_activity_interval(
        self,
        user_id: int,
        game_name: str,
        started_at: datetime,
        ended_at: datetime,
    ) -> None:
        """Фиксирует интервал для записи под общим lock, не продлевая его при сбое БД."""
        for target_date, seconds in split_interval_by_local_date(started_at, ended_at):
            key = (user_id, game_name, target_date)
            self._pending_activity[key] = self._pending_activity.get(key, 0) + seconds

    async def _flush_pending_activity(self) -> None:
        async def save(key: tuple[int, str, date], seconds: int) -> None:
            uid, game, day = key
            await self.data_manager.update_activity(uid, game, seconds, target_date=day)

        try:
            await flush_pending(self._pending_activity, save)
        except Exception:
            logger.exception(
                "Не удалось сохранить игровое время, осталось интервалов для повтора: %s",
                len(self._pending_activity),
            )

    async def update_current_activities(self, final_save: bool = False) -> None:
        """Сохраняет подтверждённые интервалы, закрывая все игры при выгрузке."""
        now = datetime.now(UTC)
        async with self._activity_lock:
            guild = self.bot.guilds[0] if self.bot.guilds else None
            for uid in list(self.current_activities):
                # Во время переподключения кэш Discord может быть пустым.
                stale = (
                    self._disconnected_at is None
                    and guild is not None
                    and guild.get_member(uid) is None
                )
                self._checkpoint(uid, self._disconnected_at or now, close=final_save or stale)
            await self._flush_pending_activity()

    @commands.Cog.listener()
    async def on_presence_update(self, before: discord.Member, after: discord.Member) -> None:
        """Завершает прежнюю игру и отслеживает первую игру в новом статусе."""
        if after.bot:
            return
        try:
            now = datetime.now(UTC)
            uid = after.id
            game = None if is_application(after) else _playing_game(after)
            async with self._activity_lock:
                if self._guild_unavailable:
                    return
                current = self.current_activities.get(uid)
                if self._disconnected_at is not None:
                    # При RESUME Discord повторяет события без времени изменения.
                    # before — снимок, after уже может содержать следующий статус.
                    if current and (current.game != game or _playing_game(before) != game):
                        self._checkpoint(uid, self._disconnected_at, close=True)
                        await self._flush_pending_activity()
                    return
                if current is not None and current.game == game:
                    return
                self._checkpoint(uid, now, close=True)
                if game is not None:
                    self.current_activities[uid] = _GameSession(game, now)
                await self._flush_pending_activity()
        except Exception:
            logger.exception("Ошибка при обработке изменения присутствия %s", after.id)

    @tasks.loop(seconds=60)
    async def periodic_save(self) -> None:
        """
        Периодически обновляет время текущих активных сессий в БД.

        Запускается каждые 5 минут и вызывает метод update_current_activities
        для сохранения прогресса текущих игровых сессий в базу данных.
        Это позволяет не потерять данные при перезапуске бота или сбоях.
        """
        logger.debug("periodic_save: Запуск периодического сохранения...")
        try:
            await self.update_current_activities()
            logger.debug("periodic_save: Периодическое сохранение завершено.")
            await run_automatic_daily_report(self, flush=False)
            await run_automatic_monthly_report(self)
        except Exception as e:
            logger.error(f"Ошибка в задаче periodic_save: {e}", exc_info=True)

    @periodic_save.before_loop
    async def before_periodic_save(self) -> None:
        """Ждёт заполнения кэша до первого сохранения и проверки отчётов."""
        await self.bot.wait_until_ready()

    @tasks.loop(time=time(hour=9, minute=0, tzinfo=UTC))  # 12:00 МСК
    async def monthly_report(self) -> None:
        """
        Выполняет автоматическую логику ежемесячного отчета.

        Запускается в 12:00 по московскому времени (09:00 UTC) 1-го числа каждого месяца.
        Вызывает функцию run_automatic_monthly_report для генерации и отправки
        отчета об активности за предыдущий месяц.
        """
        logger.info("monthly_report: Запуск автоматической задачи ежемесячного отчета...")
        await run_automatic_monthly_report(self)
        logger.info("monthly_report: Автоматическая задача ежемесячного отчета завершена.")

    @monthly_report.before_loop
    async def before_monthly_report(self) -> None:
        """Ждёт готовности клиента перед месячным отчётом."""
        await self.bot.wait_until_ready()

    @tasks.loop(time=time(hour=21, minute=0, tzinfo=UTC))  # 00:00 МСК
    async def daily_report(self) -> None:
        """
        Выполняет автоматическую логику ежедневного отчета.

        Запускается в 00:00 по московскому времени (21:00 UTC) каждый день.
        Вызывает функцию run_automatic_daily_report для генерации и отправки
        отчета об активности за предыдущий день, а также переноса данных
        из daily_activity в monthly_activity.
        """
        now = datetime.now(MOSCOW_TZ)
        logger.info(
            "daily_report: Запуск автоматической задачи ежедневного отчета... "
            f"(фактическое время: {now.strftime('%Y-%m-%d %H:%M:%S %Z')})"
        )
        await run_automatic_daily_report(self)
        now_end = datetime.now(MOSCOW_TZ)
        logger.info(
            "daily_report: Автоматическая задача ежедневного отчета завершена. "
            f"(фактическое время: {now_end.strftime('%Y-%m-%d %H:%M:%S %Z')})"
        )

    @daily_report.before_loop
    async def before_daily_report(self) -> None:
        """Ждёт готовности клиента перед ежедневным отчётом."""
        await self.bot.wait_until_ready()

    @commands.hybrid_command(  # type: ignore[arg-type]
        name="activity", description="Показать текущую статистику игровой активности за сегодня."
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.describe(
        test_mode="[Только для теста] Использовать тестовые данные, если реальных нет."
    )
    @command_error_handler
    async def activity_command(self, ctx: commands.Context, test_mode: bool = False) -> None:
        """Показывает статистику игровой активности за СЕГОДНЯШНИЙ день.

        Доступно администраторам. Позволяет использовать тестовые данные.
        """
        logger.info(
            f"Команда /activity вызвана пользователем {ctx.author} "
            f"(ID: {ctx.author.id}), test_mode={test_mode}"
        )
        await self.update_current_activities()
        today_data = await self.data_manager.get_daily_stats(moscow_today())

        if not today_data and test_mode:
            logger.info("Генерация тестовых данных для /activity.")
            today_data = {ctx.author.id: {"Test Game 1": 3660, "Test Game 2": 1800}}
            if ctx.guild:
                members = [m for m in ctx.guild.members if not m.bot and m.id != ctx.author.id][:2]
                if len(members) > 0:
                    today_data[members[0].id] = {"Another Game": 7200}
                if len(members) > 1:
                    today_data[members[1].id] = {"Test Game 1": 1200, "Third Game": 5000}

        if not today_data:
            await safe_send(ctx, "Сегодня пока никто не играл в игры 😢", ephemeral=True)
            return

        view = ActivityView(self.bot, today_data, ctx=ctx, report_type="command")
        prefix = "**[ТЕСТ]** " if test_mode else ""
        message_content = f"{prefix}Статистика активности за сегодня:"
        # Кнопки статистики должны быть доступны всем участникам.
        message = await ctx.send(
            content=f"{message_content}\n{view.get_current_content()}", view=view
        )
        view.message = message  # Для отключения кнопок по таймауту

    @commands.hybrid_command(  # type: ignore[arg-type]
        name="report_daily", description="[Админ] Отправить отчет об активности за указанный день."
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.describe(year="Год (например, 2024).", month="Месяц (1-12).", day="День (1-31).")
    @command_error_handler
    async def report_daily_command(
        self, ctx: commands.Context, year: int, month: int, day: int
    ) -> None:
        """Позволяет администратору вручную запустить генерацию и отправку ежедневного отчета.

        Отчет генерируется за конкретную дату. Не выполняет перенос данных.
        """
        logger.info(
            f"Команда /report_daily вызвана {ctx.author} для даты {year}-{month:02d}-{day:02d}"
        )
        try:
            target_date = date(year, month, day)
        except ValueError:
            await safe_send_error(ctx, "Некорректная дата. Проверьте год, месяц и день.")
            return

        if target_date >= moscow_today():
            await safe_send_error(ctx, "Нельзя генерировать отчет за сегодня или будущую дату.")
            return

        await ctx.defer(ephemeral=True)
        report_channel = ctx.channel if isinstance(ctx.channel, discord.TextChannel) else None
        success = await send_daily_report(
            target_date, self.bot, self.data_manager, channel=report_channel
        )

        date_str = target_date.strftime("%d.%m.%Y")
        if success:
            await safe_send(
                ctx,
                f"Ежедневный отчет за {date_str} успешно отправлен (или данных не было).",
                ephemeral=True,
            )
        else:
            await safe_send(
                ctx,
                f"Не удалось отправить ежедневный отчет за {date_str}. Проверьте логи.",
                ephemeral=True,
            )

    @commands.hybrid_command(  # type: ignore[arg-type]
        name="report_monthly",
        description="[Админ] Отправить отчет об активности за указанный месяц.",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.describe(year="Год (например, 2024).", month="Месяц (1-12).")
    @command_error_handler
    async def report_monthly_command(self, ctx: commands.Context, year: int, month: int) -> None:
        """Позволяет администратору вручную запустить генерацию и отправку ежемесячного отчета.

        Отчет генерируется за конкретный месяц и год.
        """
        logger.info(f"Команда /report_monthly вызвана {ctx.author} для периода {year}-{month:02d}")
        if not 1 <= month <= 12:
            await safe_send_error(ctx, "Неверный номер месяца. Укажите число от 1 до 12.")
            return
        today = moscow_today()
        if not 2020 <= year <= today.year + 1:
            await safe_send_error(ctx, "Некорректный год.")
            return

        if year > today.year or (year == today.year and month >= today.month):
            await safe_send_error(
                ctx, "Нельзя генерировать месячный отчет за текущий или будущий месяц."
            )
            return

        await ctx.defer(ephemeral=True)
        report_channel = ctx.channel if isinstance(ctx.channel, discord.TextChannel) else None
        success = await send_monthly_report(
            year, month, self.bot, self.data_manager, channel=report_channel
        )

        month_name = MONTH_NAMES_RU.get(month, str(month))
        if success:
            await safe_send(
                ctx,
                f"Ежемесячный отчет за {month_name} {year} успешно отправлен (или данных не было).",
                ephemeral=True,
            )
        else:
            await safe_send(
                ctx,
                f"Не удалось отправить ежемесячный отчет за {year}-{month:02d}. Проверьте логи.",
                ephemeral=True,
            )


async def setup(bot: commands.Bot) -> None:
    """Загружает ког ActivityTracker в бота.

    Args:
        bot: Экземпляр бота Discord.
    """
    await bot.add_cog(ActivityTracker(bot))
    logger.info("Ког ActivityTracker успешно загружен.")
