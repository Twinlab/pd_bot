"""Дневная и месячная статистика игрового времени."""

import logging
from collections import defaultdict
from datetime import date

from tortoise import Tortoise
from tortoise.expressions import F

from .models import DailyActivity, MonthlyActivity
from .time_utils import moscow_today

logger = logging.getLogger("bot.utils.activity_data_manager")


class ActivityDataManager:
    """Учитывает игровое время и переносит дневные записи в месячные итоги."""

    def __init__(self) -> None:
        """Инициализирует менеджер данных активности."""
        logger.info("Инициализация ActivityDataManager (Tortoise ORM)")

    async def update_activity(
        self,
        user_id: int,
        game_name: str,
        elapsed_seconds: int,
        *,
        target_date: date | None = None,
    ) -> None:
        """Атомарно прибавляет игровое время к дневной статистике пользователя.

        Args:
            user_id: ID пользователя Discord.
            game_name: Название игры.
            elapsed_seconds: Количество секунд, проведенных в игре.
            target_date: Дата, к которой относится интервал. По умолчанию текущая.
        """
        if elapsed_seconds > 0:
            await self.add_game_intervals(
                {(user_id, game_name, target_date or moscow_today()): elapsed_seconds}
            )

    async def add_game_intervals(self, intervals: dict[tuple[int, str, date], int]) -> None:
        """Одним запросом прибавляет завершённые игровые интервалы из очереди."""
        rows = [
            (uid, game, day.isoformat(), seconds)
            for (uid, game, day), seconds in intervals.items()
            if seconds > 0
        ]
        if not rows:
            return

        values = ", ".join(["(?, ?, ?, ?)"] * len(rows))
        await Tortoise.get_connection("default").execute_query(
            f"""
            INSERT INTO daily_activity (discord_user_id, game_name, date, seconds_played_today)
            VALUES {values}
            ON CONFLICT(discord_user_id, game_name, date) DO UPDATE SET
                seconds_played_today = seconds_played_today + excluded.seconds_played_today
            """,
            [value for row in rows for value in row],
        )

    async def get_daily_stats(
        self, target_date: date, *, strict: bool = False
    ) -> dict[int, dict[str, int]]:
        """Возвращает игровое время всех пользователей за день.

        Args:
            target_date: Дата, за которую нужно получить статистику.
            strict: Передавать ошибку чтения вызывающему коду вместо пустой статистики.

        Returns:
            Игровое время в секундах по пользователям и играм.
        """
        target_date_str = target_date.isoformat()
        daily_stats: dict[int, dict[str, int]] = defaultdict(dict)
        try:
            activities = await DailyActivity.filter(
                date=target_date_str, seconds_played_today__gt=0
            )

            for activity in activities:
                daily_stats[activity.discord_user_id][activity.game_name] = (
                    activity.seconds_played_today
                )

            logger.info(
                f"Загружена дневная статистика за {target_date_str} из БД: "
                f"{len(daily_stats)} пользователей."
            )
            return dict(daily_stats)
        except Exception as e:
            logger.error(
                f"Ошибка при получении daily_stats из БД за {target_date_str}: {e}", exc_info=True
            )
            if strict:
                raise
            return {}

    async def get_pending_daily_dates(self, before_date: date) -> list[date]:
        """Возвращает даты неперенесённых записей до ``before_date`` в порядке возрастания."""
        try:
            raw_dates = (
                await DailyActivity.filter(date__lt=before_date.isoformat())
                .distinct()
                .values_list("date", flat=True)
            )
        except Exception as e:
            logger.error("Ошибка при получении дат для архивации: %s", e, exc_info=True)
            return []

        pending_dates: list[date] = []
        for raw_date in raw_dates:
            try:
                pending_dates.append(date.fromisoformat(str(raw_date)))
            except ValueError:
                logger.error("Некорректная дата в daily_activity: %r", raw_date)

        return sorted(set(pending_dates))

    async def transfer_daily_to_monthly(self, target_date: date) -> bool:
        """В одной транзакции добавляет данные за день к месячным итогам и удаляет дневные строки.

        Returns:
            True в случае успеха, False при ошибке.
        """
        target_date_str = target_date.isoformat()
        year = target_date.year
        month = target_date.month

        try:
            from tortoise.transactions import in_transaction

            async with in_transaction():
                # За один день пара «пользователь, игра» уникальна, группировка не нужна.
                daily_records = await DailyActivity.filter(
                    date=target_date_str, seconds_played_today__gt=0
                ).all()

                if not daily_records:
                    logger.debug("Нет данных за %s для переноса.", target_date_str)
                    return True

                existing = await MonthlyActivity.filter(
                    year=year,
                    month=month,
                    discord_user_id__in=[r.discord_user_id for r in daily_records],
                    game_name__in=[r.game_name for r in daily_records],
                ).all()
                existing_keys = {(m.discord_user_id, m.game_name) for m in existing}

                to_create: list[MonthlyActivity] = []
                for record in daily_records:
                    key = (record.discord_user_id, record.game_name)
                    if key in existing_keys:
                        await MonthlyActivity.filter(
                            discord_user_id=record.discord_user_id,
                            game_name=record.game_name,
                            year=year,
                            month=month,
                        ).update(
                            total_seconds_in_month=F("total_seconds_in_month")
                            + record.seconds_played_today
                        )
                    else:
                        to_create.append(
                            MonthlyActivity(
                                discord_user_id=record.discord_user_id,
                                game_name=record.game_name,
                                year=year,
                                month=month,
                                total_seconds_in_month=record.seconds_played_today,
                            )
                        )
                        existing_keys.add(key)

                if to_create:
                    await MonthlyActivity.bulk_create(to_create)

                logger.info(
                    f"Данные за {target_date_str} агрегированы и добавлены в "
                    f"monthly_activity за {year}-{month:02d} "
                    f"(обновлено: {len(daily_records) - len(to_create)}, "
                    f"создано: {len(to_create)})."
                )

                await DailyActivity.filter(date=target_date_str).delete()
                logger.info(f"Удалены записи из daily_activity за {target_date_str}.")

                return True

        except Exception as e:
            logger.error(
                f"Ошибка при переносе данных за {target_date_str}: {e}",
                exc_info=True,
            )
            return False

    async def get_profile_games(
        self, user_id: int, *, year: int | None = None, month: int | None = None
    ) -> dict[str, int]:
        """Суммирует игры участника за месяц, год или всё время, включая дневные строки."""
        if month is not None and year is None:
            raise ValueError("Для выбора месяца нужен год")

        where = "discord_user_id = ? AND total_seconds_in_month > 0"
        params = [user_id]
        if year is not None:
            where += " AND year = ?"
            params.append(year)
        if month is not None:
            where += " AND month = ?"
            params.append(month)

        # В старой SQLite нет столбца id. При равном времени сохраняем порядок вставки.
        if month is not None:
            archive = f"""
                SELECT game_name, total_seconds_in_month
                FROM monthly_activity WHERE {where} ORDER BY rowid
            """
        else:
            archive = f"""
                SELECT game_name, SUM(total_seconds_in_month)
                FROM monthly_activity WHERE {where} GROUP BY game_name ORDER BY game_name
            """
        games: dict[str, int] = {}
        try:
            _, rows = await Tortoise.get_connection("default").execute_query(archive, params)
            games = dict(rows)
        except Exception:
            logger.exception("Не удалось прочитать игровые итоги профиля %s", user_id)
            if year is None:
                return {}

        prefix = "" if year is None else str(year)
        if month is not None:
            prefix += f"-{month:02d}"
        try:
            _, rows = await Tortoise.get_connection("default").execute_query(
                """
                SELECT game_name, SUM(seconds_played_today)
                FROM daily_activity
                WHERE discord_user_id = ? AND seconds_played_today > 0 AND date LIKE ?
                GROUP BY game_name ORDER BY game_name
                """,
                [user_id, prefix + "%"],
            )
            for game, seconds in rows:
                games[game] = games.get(game, 0) + seconds
        except Exception:
            logger.exception("Не удалось прочитать дневное время игр профиля %s", user_id)
            if year is None:
                return {}
        return games

    async def get_aggregated_monthly_stats(
        self, year: int, month: int, *, strict: bool = False, include_pending: bool = False
    ) -> dict[int, dict[str, int]]:
        """Возвращает игровое время всех пользователей за месяц.

        Args:
            year: Год отчёта.
            month: Номер месяца.
            strict: Передавать ошибку чтения вызывающему коду.
            include_pending: Учитывать ещё не перенесённые дневные записи в одном снимке.

        Returns:
            Игровое время в секундах по пользователям и играм.
        """
        if include_pending:
            from utils.wrapped_data_manager import WrappedDataManager

            try:
                return (await WrappedDataManager().get_month(year, month)).games
            except Exception:
                if strict:
                    raise
                logger.exception("Не удалось прочитать полный снимок месяца %s-%02d", year, month)
                return {}
        monthly_stats: dict[int, dict[str, int]] = defaultdict(dict)
        try:
            activities = await MonthlyActivity.filter(
                year=year, month=month, total_seconds_in_month__gt=0
            )

            for activity in activities:
                monthly_stats[activity.discord_user_id][activity.game_name] = (
                    activity.total_seconds_in_month
                )

            logger.info(
                f"Загружена агрегированная месячная статистика за {year}-{month:02d}: "
                f"{len(monthly_stats)} пользователей."
            )
            return dict(monthly_stats)
        except Exception as e:
            logger.error(
                f"Ошибка при получении агрегированной monthly_stats из БД "
                f"за {year}-{month:02d}: {e}",
                exc_info=True,
            )
            if strict:
                raise
            return {}
