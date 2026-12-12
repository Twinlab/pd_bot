"""Персональные звания по итогам года в PD Room."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .builder import PersonalWrapped

_HOUR = 3600
_HOYO = ("genshin impact", "honkai: star rail", "zenless zone zero")
_CROWN = "папа конфы"
_FALLBACK = "наш пацан"


def _matches(
    card: PersonalWrapped, games: Mapping[str, int], active_months: int, tyan_days: int
) -> list[str]:
    by_game: Counter[str] = Counter()
    for name, seconds in games.items():
        by_game[name.strip().casefold()] += seconds

    total = sum(by_game.values())
    first, second, *_ = sorted(by_game.values(), reverse=True) + [0, 0]
    dota = by_game["dota 2"]
    cs = by_game["counter-strike 2"]
    hoyo = sum(by_game[game] for game in _HOYO)
    messages = card.messages
    voice = card.voice_seconds
    reactions = card.reactions_received
    top_chat = card.message_rank in (1, 2, 3)
    top_voice = card.voice_rank in (1, 2, 3)
    top_reactions = card.reaction_rank in (1, 2, 3)

    # При равной редкости выигрывает первое совпадение в порядке согласованного списка.
    rules = {
        _CROWN: top_chat and top_voice and top_reactions,
        "наследник флудика": top_chat and messages >= 1000,
        "прописался в войсе": top_voice and voice >= 50 * _HOUR,
        "любимчик чата": top_reactions and reactions >= 100,
        "клава в ремонте": voice >= 30 * _HOUR and messages < 50,
        "микрофон сломался": messages >= 500 and voice < _HOUR,
        "на зп у гейба": min(dota, cs) >= 20 * _HOUR and (dota + cs) * 2 >= total,
        "дота головного мозга": dota >= 100 * _HOUR and dota * 10 >= total * 7,
        "кс головного мозга": cs >= 100 * _HOUR and cs * 10 >= total * 7,
        "гачашиз": hoyo >= 100 * _HOUR and hoyo * 10 >= total * 7,
        "в поисках той самой": tyan_days >= 60,
        "на два фронта": (
            second >= 10 * _HOUR and (first + second) * 10 >= total * 7 and second * 4 >= first * 3
        ),
        "однолюб": first >= 30 * _HOUR and first * 5 >= total * 4,
        "вторая смена": total >= 1000 * _HOUR,
        "игровой турист": sum(s >= 2 * _HOUR for s in by_game.values()) >= 10,
        "любит разнообразие": sum(s >= 20 * _HOUR for s in by_game.values()) >= 5,
        "байтер на реакции": messages >= 10 and reactions >= 10 and reactions * 10 >= messages * 3,
        "просто крутой чел": (
            messages >= 500 and voice >= 30 * _HOUR and total >= 50 * _HOUR and reactions >= 50
        ),
        "я тут чисто поиграть": total >= 10 * _HOUR and messages < 100,
        "я тут чисто послушать": voice >= _HOUR and messages < 10,
        "текстом удобнее": 10 <= messages < 100 and voice < _HOUR,
        "глэк": active_months >= 6,
        "ты кто?": 1 <= messages < 10 and voice < _HOUR and total < _HOUR,
        "свой в доску": (
            messages >= 100 and voice >= 5 * _HOUR and total >= 10 * _HOUR and reactions >= 10
        ),
        "печатная машинка": messages >= 100 and voice < 5 * _HOUR,
    }
    return [title for title, matched in rules.items() if matched]


def assign_titles(
    cards: Mapping[int, PersonalWrapped],
    *,
    games: Mapping[int, Mapping[str, int]],
    active_months: Mapping[int, int],
    tyan_days: Mapping[int, int],
) -> dict[int, str]:
    """Выбирает одно звание на человека по редкости среди всех получателей.

    Args:
        cards: Личные итоги с рассчитанными местами на сервере.
        games: Время в секундах по всем играм каждого участника, включая игры за пределами топа.
        active_months: Число месяцев с сообщениями или голосовой активностью.
        tyan_days: Число разных дней с сохранённой выдачей /tyan.

    Returns:
        Звания по ID участников. «папа конфы» имеет приоритет независимо от редкости.
    """
    matches = {
        uid: _matches(card, games.get(uid, {}), active_months.get(uid, 0), tyan_days.get(uid, 0))
        for uid, card in cards.items()
    }
    counts = Counter(title for titles in matches.values() for title in titles)
    return {
        uid: _CROWN if _CROWN in titles else min(titles, key=counts.__getitem__, default=_FALLBACK)
        for uid, titles in matches.items()
    }
