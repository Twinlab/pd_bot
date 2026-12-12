"""Границы значений, шрифты и оформление месячного Wrapped."""

from io import BytesIO

import pytest
from PIL import Image

from utils.wrapped.builder import NamedValue, Nomination, ServerWrapped
from utils.wrapped.cards import _value
from utils.wrapped.monthly_render import _change, _clean, _fit, _Metric
from utils.wrapped.render import render_server_card


@pytest.mark.parametrize(
    "current,previous,ready,expected",
    [
        (18420, 15000, True, "+22,8%"),
        (48600, 54000, True, "−10,0%"),
        (0, 50, True, "−100,0%"),
        (1, 0, True, "Ранее — 0"),
        (0, 0, True, "Без изменений"),
        (1, 1, True, "0%"),
        (10001, 10000, True, "Рост < 0,1%"),
        (9999, 10000, True, "Снижение < 0,1%"),
        (1, None, True, "Нет сравнения"),
        (1, 0, False, "Нет сравнения"),
        (None, 1, True, "Данные недоступны"),
    ],
)
def test_percentage(current, previous, ready, expected) -> None:
    assert _change(_Metric("", current, previous, comparison_ready=ready)) == expected


def test_time_rounding_does_not_affect_percentage() -> None:
    assert _value(59, True) == "< 1 мин"
    assert _value(0, True) == "0 мин"
    assert _value(119, True) == "1 мин"
    assert _change(_Metric("", 119, 61, True, True)) == "+95,1%"


def test_names_and_unsupported_glyphs_remain_safe() -> None:
    assert _clean("Nick\nName\u202e") == "Nick Name"
    assert "[U+" in _clean("🦄")
    name, font = _fit("Очень длинное имя " * 20, 160, 23, 21, True)
    assert name.endswith("…")
    assert font.getlength(name) <= 160


def test_montserrat_supports_russian_names_and_stat_symbols() -> None:
    text = "Ёжик… −10,5%"
    assert _clean(text) == text


def test_monthly_card_uses_wrapped_palette() -> None:
    summary = ServerWrapped(
        period_label="Август 2026",
        scope="monthly",
        total_messages=18420,
        total_voice_seconds=1944000,
        total_game_seconds=2916000,
        active_users=42,
        previous={"messages": 15000, "voice": 1620000, "games": 3240000, "users": 38},
        top_messages=[NamedValue(1, 3240), NamedValue(2, 2810), NamedValue(3, 1960)],
        top_voice=[NamedValue(2, 374400), NamedValue(4, 306000), NamedValue(1, 262800)],
        top_games=[
            ("Dota 2", 1584000),
            ("Counter-Strike 2", 684000),
            ("Minecraft", 360000),
            ("Genshin Impact", 180000),
            ("Deadlock", 60000),
        ],
        nominations=[
            Nomination("", "Разнообразие игр", 2, "8 игр"),
            Nomination("", "Сообщение месяца", 1, "47 реакций"),
            Nomination("", "Геймер", 4, "9 600 мин"),
            Nomination("", "По реакциям", 3, "342 реакции"),
        ],
    )
    names = {1: "Котобус", 2: "mango", 3: "Пельмень", 4: "Сова"}
    png = render_server_card(summary, names.__getitem__)
    im = Image.open(BytesIO(png))
    assert im.size[0] == 1200
    assert im.getpixel((0, 0)) == (255, 66, 75)


@pytest.mark.parametrize("value", [-1, True, 1.2, 2**63])
def test_bad_values_rejected(value) -> None:
    with pytest.raises(ValueError):
        _value(value)
