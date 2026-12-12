"""Дневной и месячный учёт сообщений и времени в голосовых каналах."""

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from tortoise import Tortoise
from tortoise.expressions import F
from tortoise.transactions import in_transaction

from .models import DailyUserStats, MonthlyUserStats
from .time_utils import moscow_today

logger = logging.getLogger("bot.utils.user_stats_data_manager")


@dataclass(frozen=True, slots=True)
class UserTotals:
    """Суммарные показатели одного пользователя за период.

    Attributes:
        user_id: ID пользователя Discord.
        messages: Количество сообщений.
        voice_seconds: Накопленные голосовые секунды.
    """

    user_id: int
    messages: int
    voice_seconds: int


class UserStatsDataManager:
    """CRUD и агрегаты для статистики сообщений и голоса."""

    def __init__(self) -> None:
        logger.info("Инициализация UserStatsDataManager (Tortoise ORM)")

    @staticmethod
    async def _increment_daily(rows: list[tuple[int, str, int, int]]) -> None:
        if not rows:
            return

        # Голос, сообщения и перенос дня могут конкурировать за одну строку.
        values = ", ".join(["(?, ?, ?, ?)"] * len(rows))
        await Tortoise.get_connection("default").execute_query(
            f"""
            INSERT INTO daily_user_stats (discord_user_id, date, messages, voice_seconds)
            VALUES {values}
            ON CONFLICT(discord_user_id, date) DO UPDATE SET
                messages = messages + excluded.messages,
                voice_seconds = voice_seconds + excluded.voice_seconds
            """,
            [value for row in rows for value in row],
        )

    async def add_message(self, user_id: int, *, target_date: date | None = None) -> None:
        """Учитывает сообщение на дату его отправки по Москве."""
        await self._increment_daily([(user_id, (target_date or moscow_today()).isoformat(), 1, 0)])

    async def add_voice_seconds(
        self,
        user_id: int,
        seconds: int,
        *,
        target_date: date | None = None,
    ) -> None:
        """Прибавляет голосовые секунды пользователю за указанную дату."""
        if seconds > 0:
            await self.add_voice_intervals({(user_id, target_date or moscow_today()): seconds})

    async def add_voice_intervals(self, intervals: dict[tuple[int, date], int]) -> None:
        """Одним запросом прибавляет завершённые интервалы голоса из очереди."""
        await self._increment_daily(
            [
                (uid, day.isoformat(), 0, seconds)
                for (uid, day), seconds in intervals.items()
                if seconds > 0
            ]
        )

    async def get_pending_daily_dates(self, before_date: date) -> list[date]:
        """Возвращает дневные даты, которые ещё не перенесены в месячную таблицу."""
        try:
            raw_dates = (
                await DailyUserStats.filter(date__lt=before_date.isoformat())
                .distinct()
                .values_list("date", flat=True)
            )
        except Exception as e:
            logger.error("Ошибка получения дат user-stats для переноса: %s", e, exc_info=True)
            return []

        pending_dates: list[date] = []
        for raw_date in raw_dates:
            try:
                pending_dates.append(date.fromisoformat(str(raw_date)))
            except ValueError:
                logger.error("Некорректная дата в daily_user_stats: %r", raw_date)
        return sorted(set(pending_dates))

    @staticmethod
    def merge_totals(*dicts: dict[int, UserTotals]) -> dict[int, UserTotals]:
        """Суммирует показатели каждого пользователя из нескольких источников."""
        acc: dict[int, list[int]] = defaultdict(lambda: [0, 0])
        for d in dicts:
            for uid, totals in d.items():
                acc[uid][0] += totals.messages
                acc[uid][1] += totals.voice_seconds
        return {
            uid: UserTotals(user_id=uid, messages=m, voice_seconds=v) for uid, (m, v) in acc.items()
        }

    async def transfer_daily_to_monthly(self, target_date: date) -> bool:
        """Переносит дневные строки за дату в помесячную таблицу и удаляет дневные.

        Выполняется в одной транзакции. Возвращает True при успехе.
        """
        target_str = target_date.isoformat()
        year = target_date.year
        month = target_date.month
        try:
            async with in_transaction():
                daily_rows = await DailyUserStats.filter(date=target_str).all()
                if not daily_rows:
                    logger.info(f"Нет user-stats за {target_str} для переноса.")
                    return True

                existing = await MonthlyUserStats.filter(
                    year=year,
                    month=month,
                    discord_user_id__in=[r.discord_user_id for r in daily_rows],
                ).all()
                existing_ids = {m.discord_user_id for m in existing}

                to_create: list[MonthlyUserStats] = []
                for row in daily_rows:
                    if row.discord_user_id in existing_ids:
                        await MonthlyUserStats.filter(
                            discord_user_id=row.discord_user_id, year=year, month=month
                        ).update(
                            messages=F("messages") + row.messages,
                            voice_seconds=F("voice_seconds") + row.voice_seconds,
                        )
                    else:
                        to_create.append(
                            MonthlyUserStats(
                                discord_user_id=row.discord_user_id,
                                year=year,
                                month=month,
                                messages=row.messages,
                                voice_seconds=row.voice_seconds,
                            )
                        )
                        existing_ids.add(row.discord_user_id)

                if to_create:
                    await MonthlyUserStats.bulk_create(to_create)

                await DailyUserStats.filter(date=target_str).delete()
                logger.info(
                    f"User-stats за {target_str} перенесены в {year}-{month:02d} "
                    f"(обновлено {len(daily_rows) - len(to_create)}, создано {len(to_create)})."
                )
                return True
        except Exception as e:
            logger.error(f"Ошибка переноса user-stats за {target_str}: {e}", exc_info=True)
            return False

    async def get_profile_totals(
        self, *, year: int | None = None, month: int | None = None, user_id: int | None = None
    ) -> dict[int, UserTotals]:
        """Читает данные рейтинга профиля или только личные счётчики для портала."""
        if month is not None and year is None:
            raise ValueError("Для выбора месяца нужен год")

        filters = []
        params = []
        if user_id is not None:
            filters.append("discord_user_id = ?")
            params.append(user_id)
        if year is not None:
            filters.append("year = ?")
            params.append(year)
        if month is not None:
            filters.append("month = ?")
            params.append(month)
        where = " WHERE " + " AND ".join(filters) if filters else ""

        # При равных баллах место зависит от порядка первого появления участника.
        if month is not None:
            archive = f"""
                SELECT discord_user_id, messages, voice_seconds
                FROM monthly_user_stats {where} ORDER BY id
            """
        else:
            archive = f"""
                SELECT discord_user_id, SUM(messages), SUM(voice_seconds)
                FROM monthly_user_stats {where} GROUP BY discord_user_id ORDER BY discord_user_id
            """
        totals: dict[int, UserTotals] = {}
        try:
            _, rows = await Tortoise.get_connection("default").execute_query(archive, params)
            totals = {
                uid: UserTotals(uid, messages, voice)
                for uid, messages, voice in rows
                if year is None or messages > 0 or voice > 0
            }
        except Exception:
            logger.exception("Не удалось прочитать архив сообщений и голоса для профиля")
            if year is None:
                return {}

        prefix = "" if year is None else str(year)
        if month is not None:
            prefix += f"-{month:02d}"
        daily_filter = "AND discord_user_id = ?" if user_id is not None else ""
        order = "MIN(id)" if year is not None else "discord_user_id"
        try:
            _, rows = await Tortoise.get_connection("default").execute_query(
                f"""
                SELECT discord_user_id, SUM(messages), SUM(voice_seconds)
                FROM daily_user_stats WHERE date LIKE ? {daily_filter}
                GROUP BY discord_user_id ORDER BY {order}
                """,
                [prefix + "%", user_id] if user_id is not None else [prefix + "%"],
            )
            for uid, messages, voice in rows:
                if year is not None and messages <= 0 and voice <= 0:
                    continue
                if previous := totals.get(uid):
                    messages += previous.messages
                    voice += previous.voice_seconds
                totals[uid] = UserTotals(uid, messages, voice)
        except Exception:
            logger.exception("Не удалось прочитать дневные сообщения и голос для профиля")
        return {
            uid: total
            for uid, total in totals.items()
            if total.messages > 0 or total.voice_seconds > 0
        }
