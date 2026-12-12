"""Персональные звания, их пороги и выбор по редкости."""

from dataclasses import replace

import pytest

from utils.wrapped.builder import PersonalWrapped
from utils.wrapped.titles import assign_titles

HOUR = 3600


def _card(
    uid: int = 1, messages: int = 100, voice: int = 5 * HOUR, reactions: int = 0
) -> PersonalWrapped:
    return PersonalWrapped(uid, "2026 год", messages, voice, 0, reactions, None)


def _title(
    card: PersonalWrapped, games: dict[str, int] | None = None, months: int = 0, days: int = 0
) -> str:
    games = games or {}
    uid = card.user_id
    return assign_titles(
        {uid: replace(card, game_seconds=sum(games.values()))},
        games={uid: games},
        active_months={uid: months},
        tyan_days={uid: days},
    )[uid]


@pytest.mark.parametrize(
    ("card", "title"),
    [
        (replace(_card(messages=1000), message_rank=3), "наследник флудика"),
        (replace(_card(voice=50 * HOUR), voice_rank=3), "прописался в войсе"),
        (replace(_card(messages=500, reactions=100), reaction_rank=3), "любимчик чата"),
        (_card(messages=49, voice=30 * HOUR), "клава в ремонте"),
        (_card(messages=500, voice=HOUR - 1), "микрофон сломался"),
        (_card(messages=100, reactions=30), "байтер на реакции"),
        (_card(messages=9, voice=HOUR), "я тут чисто послушать"),
        (_card(messages=10, voice=HOUR - 1), "текстом удобнее"),
        (_card(messages=1, voice=0), "ты кто?"),
        (_card(messages=100, voice=5 * HOUR - 1), "печатная машинка"),
        (_card(), "наш пацан"),
    ],
)
def test_chat_and_voice_thresholds(card: PersonalWrapped, title: str) -> None:
    assert _title(card) == title


@pytest.mark.parametrize(
    "card",
    [
        replace(_card(messages=999), message_rank=1),
        replace(_card(voice=50 * HOUR - 1), voice_rank=1),
        replace(_card(messages=500, reactions=99), reaction_rank=1),
        replace(_card(messages=1000), message_rank=4),
        _card(messages=50, voice=30 * HOUR),
        _card(messages=101, reactions=30),
        _card(messages=10, reactions=9),
    ],
)
def test_below_threshold_or_outside_top_three(card: PersonalWrapped) -> None:
    assert _title(card) == "наш пацан"


@pytest.mark.parametrize(
    ("hours", "title"),
    [
        ({"Dota 2": 20, "Counter-Strike 2": 20, "A": 40}, "на зп у гейба"),
        ({" dota 2 ": 60, "DOTA 2": 80, "A": 60}, "дота головного мозга"),
        ({"Counter-Strike 2": 140, "A": 60}, "кс головного мозга"),
        ({"Genshin Impact": 60, "Honkai: Star Rail": 30, "Zenless Zone Zero": 10}, "гачашиз"),
        ({"A": 20, "B": 15, "C": 10, "D": 5}, "на два фронта"),
        ({"A": 32, "B": 8}, "однолюб"),
        ({"A": 600, "B": 400}, "вторая смена"),
        ({str(i): 2 for i in range(10)}, "игровой турист"),
        ({str(i): 20 for i in range(5)}, "любит разнообразие"),
    ],
)
def test_all_games_count_including_those_outside_the_top_five(
    hours: dict[str, int], title: str
) -> None:
    games = {k: v * HOUR for k, v in hours.items()}
    assert _title(_card(), games) == title


def test_games_compare_seconds_before_rounding() -> None:
    assert _title(_card(), {"A": 20 * HOUR, "B": 15 * HOUR - 1}) == "наш пацан"
    assert (
        _title(_card(), {"A": 20 * HOUR, "B": 15 * HOUR, "C": 10 * HOUR, "D": 5 * HOUR + 1})
        == "наш пацан"
    )
    assert _title(_card(), {"Dota 2": 140 * HOUR, "A": 60 * HOUR + 1}) == "наш пацан"
    assert _title(_card(), {"A": 32 * HOUR, "B": 8 * HOUR + 1}) == "наш пацан"
    assert _title(_card(), {"A": 10 * HOUR, "B": 10 * HOUR - 1}) == "наш пацан"


def test_combined_thresholds() -> None:
    assert _title(_card(messages=99), {"A": 10 * HOUR}) == "я тут чисто поиграть"
    assert _title(_card(reactions=10), {"A": 10 * HOUR}) == "свой в доску"
    card = _card(messages=500, voice=30 * HOUR, reactions=50)
    assert _title(card, {"A": 29 * HOUR, "B": 21 * HOUR}) == "просто крутой чел"


def test_months_and_tyan_days_have_independent_thresholds() -> None:
    assert _title(_card(), months=5, days=59) == "наш пацан"
    assert _title(_card(), months=6) == "глэк"
    assert _title(_card(), days=60) == "в поисках той самой"


def test_rarity_counts_only_eligible_users_and_breaks_ties_by_rule_order() -> None:
    cards = {1: _card(), 2: _card(2), 3: _card(3)}
    months = {1: 6, 2: 6, 4: 6, 5: 6}
    days = {1: 60, 2: 60, 3: 60}
    for group in (cards, dict(reversed(cards.items()))):
        titles = assign_titles(group, games={}, active_months=months, tyan_days=days)
        assert titles == {1: "глэк", 2: "глэк", 3: "в поисках той самой"}
    assert _title(_card(), months=6, days=60) == "в поисках той самой"


def test_crown_wins_even_over_a_rarer_title() -> None:
    first = replace(_card(1), message_rank=1, voice_rank=2, reaction_rank=3)
    second = replace(_card(2), message_rank=2, voice_rank=3, reaction_rank=1)
    titles = assign_titles({1: first, 2: second}, games={}, active_months={}, tyan_days={1: 60})
    assert titles == {1: "папа конфы", 2: "папа конфы"}


def test_empty_cohort() -> None:
    assert assign_titles({}, games={}, active_months={}, tyan_days={}) == {}
