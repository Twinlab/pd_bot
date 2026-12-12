"""Серверные и личные итоги по сообщениям, голосу, играм и реакциям."""

from dataclasses import dataclass, field

from utils import time_utils
from utils.top_reactions_data_manager import TopReactionsDataManager
from utils.user_stats_data_manager import UserTotals
from utils.wrapped_data_manager import MonthlySnapshot, WrappedDataManager

from .monthly import (
    NamedValue,
    Nomination,
    ServerWrapped,
    WrappedScope,
    build_period_wrapped,
    previous_snapshot,
)
from .titles import assign_titles

__all__ = [
    "NamedValue",
    "Nomination",
    "PersonalWrapped",
    "ServerWrapped",
    "WrappedScope",
    "build_personal_cards",
    "build_personal_wrapped",
    "build_server_wrapped",
]


@dataclass(slots=True)
class PersonalWrapped:
    """Персональная сводка пользователя за год."""

    user_id: int
    period_label: str
    messages: int
    voice_seconds: int
    game_seconds: int
    reactions_received: int
    favorite_game: str | None
    top_games: list[tuple[str, int]] = field(default_factory=list)
    message_rank: int | None = None
    voice_rank: int | None = None
    reaction_rank: int | None = None
    reaction_total: int = 0
    total_users: int = 0
    footnote: str | None = None
    previous: dict[str, int] = field(default_factory=dict)
    title: str | None = None


async def build_server_wrapped(
    *,
    scope: WrappedScope,
    year: int,
    month: int | None,
    reactions_mgr: TopReactionsDataManager,
    top_limit: int,
    data_since: str | None = None,
    allowed_channel_ids: set[int] | None = None,
    excluded_message_ids: set[int] | None = None,
    excluded_user_ids: set[int] | None = None,
    ignore_self_reactions: bool = True,
    guild_id: int | None = None,
) -> ServerWrapped:
    """Строит серверную wrapped-сводку за период."""
    if scope == "monthly" and month is None:
        raise ValueError("Для месячного wrapped нужен номер месяца")
    return await build_period_wrapped(
        year=year,
        month=month if scope == "monthly" else None,
        manager=WrappedDataManager(),
        reactions_mgr=reactions_mgr,
        top_limit=top_limit,
        data_since=data_since,
        allowed_channel_ids=allowed_channel_ids or set(),
        excluded_message_ids=excluded_message_ids or set(),
        excluded_user_ids=excluded_user_ids or set(),
        ignore_self_reactions=ignore_self_reactions,
        guild_id=guild_id,
    )


def _ranks(values: dict[int, int]) -> dict[int, int]:
    ranked = sorted(
        (uid for uid, value in values.items() if value > 0), key=lambda uid: (-values[uid], uid)
    )
    return {uid: rank for rank, uid in enumerate(ranked, 1)}


def _personal_previous(
    user_id: int, available: dict[str, int], old: MonthlySnapshot | None
) -> dict[str, int]:
    previous: dict[str, int] = {}
    if old is None:
        return previous
    # Отсутствие участника в архиве не означает подтверждённый ноль.
    if "messages" in available and user_id in old.users:
        previous["messages"] = old.users[user_id].messages
        previous["voice"] = old.users[user_id].voice_seconds
    if "games" in available and user_id in old.games:
        previous["games"] = sum(old.games[user_id].values())
    return previous


async def build_personal_cards(
    *,
    year: int,
    reactions_mgr: TopReactionsDataManager,
    member_ids: set[int] | None = None,
    snapshot: MonthlySnapshot | None = None,
    requested_id: int | None = None,
    footnote: str | None = None,
    data_since: str | None = None,
) -> dict[int, PersonalWrapped]:
    """Рассчитывает места и звания один раз для всего набора личных карточек.

    Args:
        year: Отчётный год.
        reactions_mgr: Источник рейтинга авторов.
        member_ids: Доступные участники сервера без ботов для расчёта редкости.
        snapshot: Уже прочитанная статистика при первом выборе адресатов.
        requested_id: При ручном просмотре нужна карточка и для неактивного участника.
        footnote: Подпись об источнике статистики.
        data_since: Дата начала сбора данных для сравнения с прошлым годом.
    """
    if year > time_utils.moscow_today().year:
        raise ValueError("Нельзя построить wrapped за будущий год")
    manager = WrappedDataManager()
    if snapshot is None:
        snapshot = await manager.get_year(year)
    users = snapshot.users
    recipients = {
        uid
        for uid, totals in users.items()
        if (totals.messages or totals.voice_seconds) and (member_ids is None or uid in member_ids)
    }
    if requested_id is None and not recipients:
        return {}

    entries = await reactions_mgr.get_top_authors(
        "year", 100000, year=year, timezone=time_utils.MOSCOW_TZ, strict=True
    )
    reactions = {e.author_id: e.total_reactions for e in entries}
    available, old = await previous_snapshot(manager, snapshot, year, None, data_since)
    # Места сохраняют общий рейтинг сервера. Для редкости учитываем только адресатов.
    message_ranks = _ranks({uid: totals.messages for uid, totals in users.items()})
    voice_ranks = _ranks({uid: totals.voice_seconds for uid, totals in users.items()})
    reaction_ranks = _ranks(reactions)

    def card(uid: int) -> PersonalWrapped:
        totals = users.get(uid, UserTotals(uid, 0, 0))
        games = snapshot.games.get(uid, {})
        top_games = sorted(games.items(), key=lambda item: (-item[1], item[0]))[:5]
        return PersonalWrapped(
            user_id=uid,
            period_label=f"{year} год",
            messages=totals.messages,
            voice_seconds=totals.voice_seconds,
            game_seconds=sum(games.values()),
            reactions_received=reactions.get(uid, 0),
            favorite_game=top_games[0][0] if top_games else None,
            top_games=top_games,
            message_rank=message_ranks.get(uid),
            voice_rank=voice_ranks.get(uid),
            reaction_rank=reaction_ranks.get(uid),
            reaction_total=len(reactions),
            total_users=len(users),
            footnote=footnote,
            previous=_personal_previous(uid, available, old),
        )

    cards = {uid: card(uid) for uid in recipients}
    if cards:
        titles = assign_titles(
            cards,
            games=snapshot.games,
            active_months=snapshot.active_months,
            tyan_days=await manager.get_tyan_days(year),
        )
        for uid, title in titles.items():
            cards[uid].title = title
    if requested_id is not None and requested_id not in cards:
        cards[requested_id] = card(requested_id)
    return cards


async def build_personal_wrapped(
    *,
    user_id: int,
    year: int,
    reactions_mgr: TopReactionsDataManager,
    member_ids: set[int] | None = None,
    footnote: str | None = None,
    data_since: str | None = None,
) -> PersonalWrapped:
    """Возвращает одну карточку с тем же расчётом редкости, что и при рассылке."""
    cards = await build_personal_cards(
        year=year,
        reactions_mgr=reactions_mgr,
        member_ids=member_ids,
        requested_id=user_id,
        footnote=footnote,
        data_since=data_since,
    )
    return cards[user_id]
