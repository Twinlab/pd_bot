"""Месячные и годовые итоги сервера с динамикой и номинациями."""

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from utils.time_utils import MONTH_NAMES_RU, MOSCOW_TZ, moscow_today
from utils.top_reactions_data_manager import TopReactionsDataManager
from utils.wrapped_data_manager import MonthlySnapshot, WrappedDataManager

logger = logging.getLogger("bot.wrapped.monthly")


WrappedScope = Literal["monthly", "yearly"]


@dataclass(frozen=True, slots=True)
class NamedValue:
    """Пара «пользователь → число» для топов."""

    user_id: int
    value: int


@dataclass(frozen=True, slots=True)
class Nomination:
    """Одна номинация wrapped."""

    emoji: str
    title: str
    user_id: int | None
    detail: str


@dataclass(slots=True)
class ServerWrapped:
    """Серверная сводка за период."""

    period_label: str
    scope: WrappedScope
    total_messages: int
    total_voice_seconds: int
    total_game_seconds: int
    active_users: int
    top_messages: list[NamedValue] = field(default_factory=list)
    top_voice: list[NamedValue] = field(default_factory=list)
    top_games: list[tuple[str, int]] = field(default_factory=list)
    nominations: list[Nomination] = field(default_factory=list)
    footnote: str | None = None
    previous: dict[str, int] = field(default_factory=dict)
    message_url: str | None = None


def _totals(snapshot: MonthlySnapshot) -> dict[str, int]:
    active = {uid for uid, t in snapshot.users.items() if t.messages or t.voice_seconds}
    active.update(snapshot.games)
    return {
        "messages": sum(t.messages for t in snapshot.users.values()),
        "voice": sum(t.voice_seconds for t in snapshot.users.values()),
        "games": sum(sum(g.values()) for g in snapshot.games.values()),
        "users": len(active),
    }


def _plural(value: int, forms: tuple[str, str, str]) -> str:
    if 11 <= value % 100 <= 14:
        return forms[2]
    return forms[0] if value % 10 == 1 else forms[1] if 2 <= value % 10 <= 4 else forms[2]


def _yearly_playtime(seconds: int) -> str:
    if seconds <= 0:
        return "0 мин"
    if seconds < 60:
        return "< 1 мин"
    hours, rem = divmod(seconds, 3600)
    minutes = rem // 60
    if hours > 0:
        return (
            f"{hours:,} ч {minutes} мин".replace(",", " ")
            if minutes
            else f"{hours:,} ч".replace(",", " ")
        )
    return f"{minutes} мин"


async def build_period_wrapped(
    *,
    year: int,
    month: int | None,
    manager: WrappedDataManager,
    reactions_mgr: TopReactionsDataManager,
    top_limit: int,
    data_since: str | None,
    allowed_channel_ids: set[int],
    excluded_message_ids: set[int],
    excluded_user_ids: set[int],
    ignore_self_reactions: bool,
    guild_id: int | None,
) -> ServerWrapped:
    """Собирает месяц или год; сравнивает закрытые периоды с доступной историей.

    Args:
        year: Год отчёта.
        month: Номер месяца; None для годового отчёта.
        manager: Строгий источник месячных снимков.
        reactions_mgr: Источник рейтингов реакций.
        top_limit: Число строк рейтингов, не больше пяти.
        data_since: Подтверждённая дата начала сбора.
        allowed_channel_ids: Каналы, доступные всем участникам.
        excluded_message_ids: Служебные сообщения и ручные исключения.
        excluded_user_ids: Авторы и реакторы, исключённые из рейтинга.
        ignore_self_reactions: Исключать реакции автора.
        guild_id: Сервер для канонической ссылки на сообщение.

    Raises:
        Exception: Ошибка чтения текущего периода.
    """
    yearly = month is None
    start = date(year, month or 1, 1)
    if start > moscow_today():
        raise ValueError("Нельзя построить wrapped за будущий период")
    current = await manager.get_year(year) if yearly else await manager.get_month(year, month)
    totals = _totals(current)
    previous, _ = await previous_snapshot(manager, current, year, month, data_since)

    limit = min(5, max(1, top_limit))
    top_messages = sorted(
        (NamedValue(uid, t.messages) for uid, t in current.users.items() if t.messages > 0),
        key=lambda entry: (-entry.value, entry.user_id),
    )[:limit]
    top_voice = sorted(
        (
            NamedValue(uid, t.voice_seconds)
            for uid, t in current.users.items()
            if t.voice_seconds > 0
        ),
        key=lambda entry: (-entry.value, entry.user_id),
    )[:limit]
    per_game: dict[str, int] = defaultdict(int)
    for games in current.games.values():
        for name, seconds in games.items():
            per_game[name] += seconds
    nominations: list[Nomination] = []
    diversity = {
        uid: sum(seconds > 3600 for seconds in games.values())
        for uid, games in current.games.items()
    }
    if any(diversity.values()):
        uid = min(diversity, key=lambda uid: (-diversity[uid], uid))
        count = diversity[uid]
        nominations.append(
            Nomination(
                "🎮",
                "Разнообразие игр",
                uid,
                f"{count} {_plural(count, ('игра', 'игры', 'игр'))}",
            )
        )

    leaders = await reactions_mgr.get_leaderboard(
        "year" if yearly else "month",
        1,
        year=year,
        month=month,
        allowed_channel_ids=allowed_channel_ids,
        excluded_message_ids=excluded_message_ids,
        excluded_user_ids=excluded_user_ids,
        ignore_self_reactions=ignore_self_reactions,
        timezone=MOSCOW_TZ,
        strict=True,
    )
    message_url = None
    if leaders:
        best = leaders[0]
        count = best.reactor_count
        nominations.append(
            Nomination(
                "💬",
                "Сообщение года" if yearly else "Сообщение месяца",
                best.author_id,
                f"{count:,} {_plural(count, ('реакция', 'реакции', 'реакций'))}".replace(",", " "),
            )
        )
        if guild_id is not None and best.channel_id in allowed_channel_ids:
            message_url = (
                f"https://discord.com/channels/{guild_id}/{best.channel_id}/{best.message_id}"
            )

    if current.games:
        gamer = min(current.games, key=lambda uid: (-sum(current.games[uid].values()), uid))
        minutes = sum(current.games[gamer].values()) // 60
        detail = f"{minutes:,} мин".replace(",", " ") if minutes else "< 1 мин"
        if yearly:
            detail = _yearly_playtime(sum(current.games[gamer].values()))
        nominations.append(Nomination("🎮", "Геймер", gamer, detail))
    authors = await reactions_mgr.get_top_authors(
        "year" if yearly else "month",
        1,
        year=year,
        month=month,
        allowed_channel_ids=allowed_channel_ids,
        excluded_message_ids=excluded_message_ids,
        excluded_user_ids=excluded_user_ids,
        ignore_self_reactions=ignore_self_reactions,
        timezone=MOSCOW_TZ,
        strict=True,
    )
    if authors:
        count = authors[0].total_reactions
        nominations.append(
            Nomination(
                "⭐",
                "По реакциям",
                authors[0].author_id,
                f"{count:,} {_plural(count, ('реакция', 'реакции', 'реакций'))}".replace(",", " "),
            )
        )

    return ServerWrapped(
        period_label=f"{year} год" if yearly else f"{MONTH_NAMES_RU[month or 1]} {year}",
        scope="yearly" if yearly else "monthly",
        total_messages=totals["messages"],
        total_voice_seconds=totals["voice"],
        total_game_seconds=totals["games"],
        active_users=totals["users"],
        top_messages=top_messages,
        top_voice=top_voice,
        top_games=sorted(per_game.items(), key=lambda item: (-item[1], item[0]))[:5],
        nominations=nominations,
        previous=previous,
        message_url=message_url,
    )


async def previous_snapshot(
    manager: WrappedDataManager,
    current: MonthlySnapshot,
    year: int,
    month: int | None,
    data_since: str | None,
) -> tuple[dict[str, int], MonthlySnapshot | None]:
    """Допускает сравнение только при подтверждённой истории обоих периодов."""
    yearly = month is None
    month_number = month or 1
    end = (
        date(year + 1, 1, 1)
        if yearly
        else date(year + (month_number == 12), 1 if month_number == 12 else month_number + 1, 1)
    )
    prior = (
        date(year - 1, 1, 1)
        if yearly
        else date(year - (month_number == 1), 12 if month_number == 1 else month_number - 1, 1)
    )
    try:
        since = date.fromisoformat(data_since) if data_since else None
    except ValueError:
        since = None
    if since is None or since > prior or end > moscow_today():
        return {}, None
    try:
        old = (
            await manager.get_year(prior.year)
            if yearly
            else await manager.get_month(prior.year, prior.month)
        )
    except Exception:
        logger.exception("Предыдущий период недоступен: wrapped без сравнения")
        return {}, None
    totals = _totals(old)
    all_months = frozenset(range(1, 13))
    users_ready = bool(old.users) and (
        not yearly or old.user_months == current.user_months == all_months
    )
    games_ready = bool(old.games) and (
        not yearly or old.game_months == current.game_months == all_months
    )
    previous: dict[str, int] = {}
    if users_ready:
        previous.update(messages=totals["messages"], voice=totals["voice"])
    if games_ready:
        previous["games"] = totals["games"]
    if users_ready and games_ready:
        previous["users"] = totals["users"]
    return previous, old
