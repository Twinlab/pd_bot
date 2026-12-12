"""Согласованные снимки статистики за месяц или год для Wrapped."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from tortoise.functions import Count
from tortoise.transactions import in_transaction

from utils.models import DailyActivity, DailyUserStats, MonthlyActivity, MonthlyUserStats, TyanRoll
from utils.user_stats_data_manager import UserStatsDataManager, UserTotals


@dataclass(frozen=True)
class MonthlySnapshot:
    """Данные за выбранный период с учётом ещё не перенесённых дневных записей."""

    users: dict[int, UserTotals]
    games: dict[int, dict[str, int]]
    user_months: frozenset[int] = frozenset()
    game_months: frozenset[int] = frozenset()
    active_months: dict[int, int] = field(default_factory=dict)


class WrappedDataManager:
    """Читает данные отчёта в одной транзакции; ошибки передаёт вызывающему коду."""

    async def get_month(self, year: int, month: int) -> MonthlySnapshot:
        """Возвращает согласованный снимок месяца.

        Args:
            year: Год отчёта.
            month: Месяц от 1 до 12.

        Raises:
            ValueError: Некорректный период или отрицательный счётчик.
            Exception: Ошибка чтения БД, при которой отчёт нельзя публиковать.
        """
        date(year, month, 1)
        return await self._read(year, month)

    async def get_year(self, year: int) -> MonthlySnapshot:
        """Возвращает годовой снимок и месяцы, присутствующие в каждом источнике."""
        date(year, 1, 1)
        return await self._read(year, None)

    async def get_tyan_days(self, year: int) -> dict[int, int]:
        """Считает дни с выдачей /tyan за календарный год для всех участников."""
        rows = (
            await TyanRoll.filter(date__gte=date(year, 1, 1), date__lte=date(year, 12, 31))
            .group_by("discord_user_id")
            .annotate(days=Count("date", distinct=True))
            .values("discord_user_id", "days")
        )
        return {row["discord_user_id"]: row["days"] for row in rows}

    async def _read(self, year: int, month: int | None) -> MonthlySnapshot:
        filters = {"year": year}
        prefix = f"{year:04d}-"
        if month is not None:
            filters["month"] = month
            prefix += f"{month:02d}-"
        async with in_transaction() as connection:
            monthly = await MonthlyUserStats.filter(**filters).using_db(connection)
            daily = await DailyUserStats.filter(date__startswith=prefix).using_db(connection)
            monthly_games = await MonthlyActivity.filter(**filters).using_db(connection)
            daily_games = await DailyActivity.filter(date__startswith=prefix).using_db(connection)

        # Перенос дневных записей тоже транзакционный: один и тот же день
        # не может попасть в обе половины этого снимка.
        user_parts: list[dict[int, UserTotals]] = []
        user_months: set[int] = set()
        months_by_user: dict[int, set[int]] = defaultdict(set)
        rows: list[MonthlyUserStats | DailyUserStats] = [*monthly, *daily]
        for row in rows:
            if row.messages < 0 or row.voice_seconds < 0:
                raise ValueError("Отрицательный счётчик активности")
            row_month = row.month if isinstance(row, MonthlyUserStats) else int(row.date[5:7])
            user_months.add(row_month)
            if row.messages or row.voice_seconds:
                months_by_user[row.discord_user_id].add(row_month)
            user_parts.append(
                {
                    row.discord_user_id: UserTotals(
                        row.discord_user_id, row.messages, row.voice_seconds
                    )
                }
            )
        games: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for game_row in monthly_games:
            if game_row.total_seconds_in_month < 0:
                raise ValueError("Отрицательное игровое время")
            if game_row.total_seconds_in_month:
                games[game_row.discord_user_id][game_row.game_name] += (
                    game_row.total_seconds_in_month
                )
        for daily_row in daily_games:
            if daily_row.seconds_played_today < 0:
                raise ValueError("Отрицательное игровое время")
            if daily_row.seconds_played_today:
                games[daily_row.discord_user_id][daily_row.game_name] += (
                    daily_row.seconds_played_today
                )
        return MonthlySnapshot(
            UserStatsDataManager.merge_totals(*user_parts),
            {uid: dict(values) for uid, values in games.items()},
            frozenset(user_months),
            frozenset(row.month for row in monthly_games)
            | frozenset(int(row.date[5:7]) for row in daily_games),
            active_months={uid: len(months) for uid, months in months_by_user.items()},
        )
