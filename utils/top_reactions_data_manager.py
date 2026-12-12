"""Рейтинги сообщений и авторов по реакциям из Discord и исторических счётчиков."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any, Literal

from tortoise import Tortoise

from .models import MessageReactor, ReactedMessage

logger = logging.getLogger("bot.utils.top_reactions_data_manager")

PeriodType = Literal["month", "year", "all"]


@dataclass(frozen=True, slots=True)
class LeaderboardEntry:
    """Одна позиция в лидерборде сообщений.

    Attributes:
        message_id: ID сообщения Discord.
        channel_id: ID канала, где сообщение опубликовано.
        author_id: ID автора сообщения.
        content: Текст сообщения (уже обрезанный).
        jump_url: Прямая ссылка на сообщение.
        posted_at: Дата публикации.
        reactor_count: Количество уникальных реакторов (или сумма реакций для исторических).
        is_historical: True, если данные взяты из исторического импорта (нет user_ids).
    """

    message_id: int
    channel_id: int
    author_id: int
    content: str
    jump_url: str
    posted_at: datetime
    reactor_count: int
    is_historical: bool


@dataclass(frozen=True, slots=True)
class AuthorLeaderboardEntry:
    """Одна позиция в лидерборде авторов.

    Attributes:
        author_id: ID автора.
        total_reactions: Сумма уникальных реакторов (или historical) по всем
            сообщениям автора в выбранном диапазоне.
        message_count: Сколько сообщений автора реально учтено в сумме
            (то есть имели хотя бы одну реакцию или historical_count > 0).
    """

    author_id: int
    total_reactions: int
    message_count: int


def _next_month(year: int, month: int) -> tuple[int, int]:
    """Возвращает (year, month) следующего календарного месяца."""
    if month == 12:
        return year + 1, 1
    return year, month + 1


def _to_datetime(value: Any) -> datetime:
    """Без преобразований ORM время из SQLite может прийти строкой или datetime."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        # SQLite иногда хранит timestamp с пробелом вместо 'T'.
        return datetime.fromisoformat(value.replace(" ", "T"))
    raise TypeError(f"Не могу привести {type(value).__name__} к datetime")


def resolve_period_range(
    period: PeriodType,
    *,
    now: datetime | None = None,
    year: int | None = None,
    month: int | None = None,
    timezone: tzinfo = UTC,
) -> tuple[datetime | None, datetime | None]:
    """Возвращает границы периода публикации в UTC, исключая правую границу.

    Явные год и месяц имеют приоритет над ``period``. Месяц без года относится
    к текущему году в ``timezone``, год без месяца охватывает весь год.
    Для ``all`` без даты обе границы равны None.
    """
    if now is None:
        now = datetime.now(timezone)
    else:
        now = now.astimezone(timezone)

    if year is not None and month is not None:
        start = datetime(year, month, 1, tzinfo=timezone)
        ny, nm = _next_month(year, month)
        end = datetime(ny, nm, 1, tzinfo=timezone)
        return start.astimezone(UTC), end.astimezone(UTC)

    if year is not None:
        start = datetime(year, 1, 1, tzinfo=timezone)
        end = datetime(year + 1, 1, 1, tzinfo=timezone)
        return start.astimezone(UTC), end.astimezone(UTC)

    if month is not None:
        start = datetime(now.year, month, 1, tzinfo=timezone)
        ny, nm = _next_month(now.year, month)
        end = datetime(ny, nm, 1, tzinfo=timezone)
        return start.astimezone(UTC), end.astimezone(UTC)

    if period == "month":
        start = datetime(now.year, now.month, 1, tzinfo=timezone)
        ny, nm = _next_month(now.year, now.month)
        end = datetime(ny, nm, 1, tzinfo=timezone)
        return start.astimezone(UTC), end.astimezone(UTC)

    if period == "year":
        start = datetime(now.year, 1, 1, tzinfo=timezone)
        end = datetime(now.year + 1, 1, 1, tzinfo=timezone)
        return start.astimezone(UTC), end.astimezone(UTC)

    return None, None


class TopReactionsDataManager:
    """Управляет хранением и запросами для лидерборда реакций."""

    def __init__(self, content_preview_length: int = 200) -> None:
        """Задаёт предельную длину сохраняемого фрагмента сообщения."""
        self.content_preview_length = content_preview_length
        logger.info("Инициализация TopReactionsDataManager")

    @staticmethod
    def _truncate(text: str, max_len: int) -> str:
        """Обрезает текст по длине с многоточием на конце."""
        if len(text) <= max_len:
            return text
        return text[: max_len - 1] + "…"

    async def upsert_message(
        self,
        *,
        message_id: int,
        channel_id: int,
        author_id: int,
        content: str,
        jump_url: str,
        posted_at: datetime,
    ) -> None:
        """Создаёт или обновляет запись о сообщении.

        Args:
            message_id: ID сообщения Discord.
            channel_id: ID канала.
            author_id: ID автора.
            content: Текст сообщения (будет обрезан до content_preview_length).
            jump_url: Прямая ссылка на сообщение.
            posted_at: Дата публикации.
        """
        try:
            await ReactedMessage.update_or_create(
                message_id=message_id,
                defaults={
                    "channel_id": channel_id,
                    "author_id": author_id,
                    "content": self._truncate(content, self.content_preview_length),
                    "jump_url": jump_url,
                    "posted_at": posted_at,
                    "is_deleted": False,
                },
            )
        except Exception as e:
            logger.error(f"Ошибка upsert_message {message_id}: {e}", exc_info=True)

    async def add_reactor(self, *, message_id: int, user_id: int, emoji: str) -> bool:
        """Сохраняет реакцию пользователя на сообщение.

        Args:
            message_id: ID сообщения.
            user_id: ID пользователя, поставившего реакцию.
            emoji: Строковое представление эмодзи.

        Returns:
            True, если запись создана. При дубликате или ошибке возвращает False.
        """
        try:
            _, created = await MessageReactor.get_or_create(
                message_id=message_id, user_id=user_id, emoji=emoji
            )
            return created
        except Exception as e:
            logger.error(
                f"Ошибка add_reactor msg={message_id} user={user_id} emoji={emoji}: {e}",
                exc_info=True,
            )
            return False

    async def add_reactors_bulk(self, *, message_id: int, reactors: list[tuple[int, str]]) -> int:
        """Сохраняет список реакций, пропуская дубликаты.

        Args:
            message_id: ID сообщения.
            reactors: Список пар ``(user_id, emoji_str)``.

        Returns:
            Число переданных строк, включая дубликаты, или 0 при ошибке БД.
        """
        if not reactors:
            return 0
        try:
            rows = [
                MessageReactor(message_id=message_id, user_id=user_id, emoji=emoji)
                for user_id, emoji in reactors
            ]
            await MessageReactor.bulk_create(rows, ignore_conflicts=True)
            return len(rows)
        except Exception as e:
            logger.error(
                f"Ошибка add_reactors_bulk msg={message_id} count={len(reactors)}: {e}",
                exc_info=True,
            )
            return 0

    async def remove_reactor(self, *, message_id: int, user_id: int, emoji: str) -> bool:
        """Удаляет конкретную запись (message_id, user_id, emoji).

        Returns:
            True если запись удалена, False если не найдена.
        """
        try:
            deleted = await MessageReactor.filter(
                message_id=message_id, user_id=user_id, emoji=emoji
            ).delete()
            return deleted > 0
        except Exception as e:
            logger.error(
                f"Ошибка remove_reactor msg={message_id} user={user_id} emoji={emoji}: {e}",
                exc_info=True,
            )
            return False

    async def remove_all_reactors_for_message(self, message_id: int) -> int:
        """Удаляет все записи о реакциях для сообщения (на on_raw_reaction_clear)."""
        try:
            return await MessageReactor.filter(message_id=message_id).delete()
        except Exception as e:
            logger.error(f"Ошибка remove_all_reactors_for_message {message_id}: {e}", exc_info=True)
            return 0

    async def remove_emoji_for_message(self, message_id: int, emoji: str) -> int:
        """Удаляет все записи о конкретном эмодзи на сообщении (on_raw_reaction_clear_emoji)."""
        try:
            return await MessageReactor.filter(message_id=message_id, emoji=emoji).delete()
        except Exception as e:
            logger.error(
                f"Ошибка remove_emoji_for_message {message_id} emoji={emoji}: {e}", exc_info=True
            )
            return 0

    async def message_exists(self, message_id: int) -> bool:
        """Проверяет, есть ли запись о сообщении в БД."""
        return await ReactedMessage.filter(message_id=message_id).exists()

    async def mark_deleted(self, message_id: int) -> None:
        """Помечает сообщение как удалённое (jump_url не будет работать)."""
        try:
            await ReactedMessage.filter(message_id=message_id).update(is_deleted=True)
        except Exception as e:
            logger.error(f"Ошибка mark_deleted {message_id}: {e}", exc_info=True)

    async def import_historical_message(
        self,
        *,
        message_id: int,
        channel_id: int,
        author_id: int,
        content: str,
        jump_url: str,
        posted_at: datetime,
        reaction_count: int,
    ) -> bool:
        """Импортирует сообщение, сохраняя приоритет реакций из Discord.

        Returns:
            True только при создании сообщения. У существующего сообщения можно
            заполнить отсутствующий счётчик, если нет записей о реакциях.
        """
        try:
            existing = await ReactedMessage.get_or_none(message_id=message_id)
            if existing is not None:
                if existing.historical_reaction_count is None:
                    has_live = await MessageReactor.filter(message_id=message_id).exists()
                    if not has_live:
                        existing.historical_reaction_count = reaction_count
                        await existing.save(update_fields=["historical_reaction_count"])
                return False

            await ReactedMessage.create(
                message_id=message_id,
                channel_id=channel_id,
                author_id=author_id,
                content=self._truncate(content, self.content_preview_length),
                jump_url=jump_url,
                posted_at=posted_at,
                historical_reaction_count=reaction_count,
            )
            return True
        except Exception as e:
            logger.error(f"Ошибка import_historical_message {message_id}: {e}", exc_info=True)
            return False

    async def get_leaderboard(
        self,
        period: PeriodType,
        limit: int,
        *,
        year: int | None = None,
        month: int | None = None,
        author_id: int | None = None,
        allowed_channel_ids: set[int] | None = None,
        excluded_message_ids: set[int] | None = None,
        excluded_user_ids: set[int] | None = None,
        ignore_self_reactions: bool = False,
        timezone: tzinfo = UTC,
        strict: bool = False,
    ) -> list[LeaderboardEntry]:
        """Возвращает топ сообщений за указанный период.

        Для каждого сообщения считаем уникальных участников, поставивших реакцию.
        Если после фильтрации их нет, берём исторический счётчик. Сообщения
        с нулевым результатом пропускаем.

        Args:
            period: Текущий месяц, год или всё время, если дата не задана явно.
            limit: Сколько позиций вернуть.
            year: Год отчёта. Без месяца охватывает весь год.
            month: Явный месяц 1–12. Без ``year`` берёт текущий год.
            author_id: Если задан, вернуть только сообщения этого автора.
            allowed_channel_ids: Разрешённые каналы. Пустой набор запрещает все,
                None оставляет выборку без ограничения по каналам.
            excluded_message_ids: ID служебных и других исключённых сообщений.
            excluded_user_ids: Не учитывать сообщения и реакции этих участников.
            ignore_self_reactions: Пропускать реакции автора на своё сообщение.
            timezone: Часовой пояс календарных границ месяца и года.
            strict: Передавать ошибку чтения вызывающему коду.

        Returns:
            Список LeaderboardEntry, отсортированный по убыванию счётчика.
        """
        if allowed_channel_ids is not None and not allowed_channel_ids:
            return []

        try:
            start, end = resolve_period_range(
                period,
                year=year,
                month=month,
                timezone=timezone,
            )

            # Порядок параметров соответствует порядку подстановки в ON, WHERE и LIMIT.
            params: list[object] = []

            # Фильтры в ON сохраняют сообщения с историческим счётчиком,
            # даже если у них исключены все участники, поставившие реакции.
            self_join_filter = " AND mr.user_id != rm.author_id" if ignore_self_reactions else ""
            reactor_filter = ""
            if excluded_user_ids:
                ph = ",".join(["?"] * len(excluded_user_ids))
                reactor_filter = f" AND mr.user_id NOT IN ({ph})"
                params.extend(excluded_user_ids)

            where_clauses = ["rm.is_deleted = 0"]
            if allowed_channel_ids is not None:
                placeholders = ",".join(["?"] * len(allowed_channel_ids))
                where_clauses.append(f"rm.channel_id IN ({placeholders})")
                params.extend(sorted(allowed_channel_ids))
            if start is not None and end is not None:
                where_clauses.append("rm.posted_at >= ?")
                where_clauses.append("rm.posted_at < ?")
                # posted_at хранится в UTC без суффикса часового пояса. Сравниваем в том же формате.
                params.extend([start.replace(tzinfo=None), end.replace(tzinfo=None)])
            if author_id is not None:
                where_clauses.append("rm.author_id = ?")
                params.append(author_id)
            if excluded_message_ids:
                placeholders = ",".join(["?"] * len(excluded_message_ids))
                where_clauses.append(f"rm.message_id NOT IN ({placeholders})")
                params.extend(excluded_message_ids)
            if excluded_user_ids:
                ph_authors = ",".join(["?"] * len(excluded_user_ids))
                where_clauses.append(f"rm.author_id NOT IN ({ph_authors})")
                params.extend(excluded_user_ids)

            where_sql = " AND ".join(where_clauses)

            sql = f"""
                SELECT
                    rm.message_id,
                    rm.channel_id,
                    rm.author_id,
                    rm.content,
                    rm.jump_url,
                    rm.posted_at,
                    rm.historical_reaction_count,
                    COUNT(DISTINCT mr.user_id) AS live_count
                FROM reacted_messages AS rm
                LEFT JOIN message_reactors AS mr
                    ON mr.message_id = rm.message_id{self_join_filter}{reactor_filter}
                WHERE {where_sql}
                GROUP BY
                    rm.message_id, rm.channel_id, rm.author_id, rm.content,
                    rm.jump_url, rm.posted_at, rm.historical_reaction_count
                HAVING live_count > 0 OR COALESCE(rm.historical_reaction_count, 0) > 0
                ORDER BY
                    CASE WHEN live_count > 0 THEN live_count
                         ELSE COALESCE(rm.historical_reaction_count, 0) END DESC, rm.message_id ASC
                LIMIT ?
            """
            params.append(limit)

            conn = Tortoise.get_connection("default")
            _, rows = await conn.execute_query(sql, params)

            entries: list[LeaderboardEntry] = []
            for row in rows:
                live = int(row["live_count"] or 0)
                historical = row["historical_reaction_count"]
                if live > 0:
                    count = live
                    is_hist = False
                elif historical:
                    count = int(historical)
                    is_hist = True
                else:
                    continue

                entries.append(
                    LeaderboardEntry(
                        message_id=int(row["message_id"]),
                        channel_id=int(row["channel_id"]),
                        author_id=int(row["author_id"]),
                        content=row["content"],
                        jump_url=row["jump_url"],
                        posted_at=_to_datetime(row["posted_at"]),
                        reactor_count=count,
                        is_historical=is_hist,
                    )
                )

            return entries
        except Exception as e:
            logger.error(f"Ошибка get_leaderboard period={period}: {e}", exc_info=True)
            if strict:
                raise
            return []

    async def get_top_authors(
        self,
        period: PeriodType,
        limit: int,
        *,
        year: int | None = None,
        month: int | None = None,
        allowed_channel_ids: set[int] | None = None,
        excluded_message_ids: set[int] | None = None,
        excluded_user_ids: set[int] | None = None,
        ignore_self_reactions: bool = False,
        timezone: tzinfo = UTC,
        strict: bool = False,
    ) -> list[AuthorLeaderboardEntry]:
        """Возвращает топ авторов по сумме реакций на их сообщения.

        Суммируются счётчики отдельных сообщений по правилам ``get_leaderboard``.
        Один участник может дать автору по одному баллу за каждое сообщение.
        В ``message_count`` входят только сообщения с положительным счётчиком.

        Args:
            period: Текущий месяц, год или всё время, если дата не задана явно.
            limit: Сколько авторов вернуть.
            year: Год отчёта. Без месяца охватывает весь год.
            month: Явный месяц 1–12. Без ``year`` берёт текущий год.
            allowed_channel_ids: Разрешённые каналы. Пустой набор запрещает все,
                None оставляет выборку без ограничения по каналам.
            excluded_message_ids: ID служебных и других исключённых сообщений.
            excluded_user_ids: Не учитывать сообщения и реакции этих участников.
            ignore_self_reactions: Не учитывать реакции автора на своё сообщение.
            timezone: Часовой пояс календарных границ месяца и года.
            strict: Передавать ошибку чтения вызывающему коду.

        Returns:
            Список AuthorLeaderboardEntry, отсортированный по убыванию total_reactions.
        """
        if allowed_channel_ids is not None and not allowed_channel_ids:
            return []
        try:
            start, end = resolve_period_range(
                period,
                year=year,
                month=month,
                timezone=timezone,
            )

            self_filter = (
                " AND message_reactors.user_id != reacted_messages.author_id"
                if ignore_self_reactions
                else ""
            )
            reactor_filter = ""
            if excluded_user_ids:
                ph = ",".join(["?"] * len(excluded_user_ids))
                reactor_filter = f" AND message_reactors.user_id NOT IN ({ph})"
            subquery_filter = self_filter + reactor_filter

            # Каждый из двух подзапросов требует свой набор ID перед параметрами WHERE.
            params: list[object] = []
            if excluded_user_ids:
                params.extend(excluded_user_ids)
                params.extend(excluded_user_ids)

            where_clauses = ["is_deleted = 0"]
            if allowed_channel_ids is not None:
                placeholders = ",".join(["?"] * len(allowed_channel_ids))
                where_clauses.append(f"channel_id IN ({placeholders})")
                params.extend(sorted(allowed_channel_ids))
            if start is not None and end is not None:
                where_clauses.append("posted_at >= ?")
                where_clauses.append("posted_at < ?")
                # Наивный UTC под формат хранения posted_at (см. get_leaderboard).
                params.extend([start.replace(tzinfo=None), end.replace(tzinfo=None)])
            if excluded_message_ids:
                placeholders = ",".join(["?"] * len(excluded_message_ids))
                where_clauses.append(f"message_id NOT IN ({placeholders})")
                params.extend(excluded_message_ids)
            if excluded_user_ids:
                ph_authors = ",".join(["?"] * len(excluded_user_ids))
                where_clauses.append(f"author_id NOT IN ({ph_authors})")
                params.extend(excluded_user_ids)

            where_sql = " AND ".join(where_clauses)

            sql = f"""
                SELECT
                    author_id,
                    SUM(effective) AS total,
                    COUNT(*) AS msgs
                FROM (
                    SELECT
                        author_id,
                        CASE
                            WHEN (
                                SELECT COUNT(DISTINCT user_id)
                                FROM message_reactors
                                WHERE message_reactors.message_id = reacted_messages.message_id
                                {subquery_filter}
                            ) > 0 THEN (
                                SELECT COUNT(DISTINCT user_id)
                                FROM message_reactors
                                WHERE message_reactors.message_id = reacted_messages.message_id
                                {subquery_filter}
                            )
                            ELSE COALESCE(historical_reaction_count, 0)
                        END AS effective
                    FROM reacted_messages
                    WHERE {where_sql}
                ) AS per_message
                WHERE effective > 0
                GROUP BY author_id
                HAVING total > 0
                ORDER BY total DESC, author_id ASC
                LIMIT ?
            """
            params.append(limit)

            conn = Tortoise.get_connection("default")
            _, rows = await conn.execute_query(sql, params)

            return [
                AuthorLeaderboardEntry(
                    author_id=int(row["author_id"]),
                    total_reactions=int(row["total"]),
                    message_count=int(row["msgs"]),
                )
                for row in rows
            ]
        except Exception as e:
            logger.error(f"Ошибка get_top_authors period={period}: {e}", exc_info=True)
            if strict:
                raise
            return []
