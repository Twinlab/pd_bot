"""Тесты для utils.penis_utils."""

from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from config.settings import PenisConfig, PenisLengthBucket
from utils import penis_utils as game
from utils.penis_stats import Roll
from utils.penis_utils import (
    _color_for_length,
    _pick_length,
    build_penis_card,
    measure_penis,
)
from utils.ui.testing import joined_text


@pytest.fixture(autouse=True)
def stats(monkeypatch):
    store = MagicMock(record=AsyncMock())
    monkeypatch.setattr(game, "_stats", store)
    monkeypatch.setattr(game, "_rooms", {})
    monkeypatch.setattr(game, "_players", {})
    monkeypatch.setattr(game, "_rng", MagicMock(random=MagicMock(return_value=1.0)))
    monkeypatch.setattr(game, "_group_until", {})
    return store


def _settings_mock(
    *,
    nuance_chance: float = 0.0,
    not_found_user_ids: list[int] | None = None,
    nuance_text: str = "...но есть нюанс, это у тебя в жопе",
    not_found_text: str = "ошибка, пенис не найден",
    length: int = 5,
) -> MagicMock:
    """Собирает settings с подмодулем fun.penis для тестов.

    По умолчанию используется одна корзина с фиксированной длиной, чтобы выдача
    оставалась детерминированной.
    """
    s = MagicMock()
    s.fun.penis = PenisConfig()
    s.fun.penis.length_buckets = [
        PenisLengthBucket(min_length=length, max_length=length, weight=1.0)
    ]
    s.fun.penis.mutation_percent = 0
    s.fun.penis.missing_percent = 0
    s.fun.penis.anomaly_percent = 0
    s.fun.penis.delayed_chance = 0
    s.fun.penis.cheek_text = nuance_text
    s.fun.penis.nuance_chance = nuance_chance
    s.fun.penis.nuance_text = nuance_text
    s.fun.penis.not_found_user_ids = not_found_user_ids or []
    s.fun.penis.not_found_text = not_found_text
    return s


def _make_ctx(author_id: int = 1) -> MagicMock:
    ctx = MagicMock()
    ctx.send = AsyncMock()
    ctx.author = MagicMock()
    ctx.author.id = author_id
    ctx.author.mention = f"<@{author_id}>"
    return ctx


def _make_user(user_id: int) -> MagicMock:
    user = MagicMock()
    user.id = user_id
    user.mention = f"<@{user_id}>"
    return user


class TestColorForLength:
    """Цвет эмбеда по длине."""

    def test_green_for_15_plus(self):
        assert _color_for_length(15) == discord.Color.green()
        assert _color_for_length(25) == discord.Color.green()

    def test_gold_for_10_to_14(self):
        assert _color_for_length(10) == discord.Color.gold()
        assert _color_for_length(14) == discord.Color.gold()

    def test_red_for_less_than_10(self):
        assert _color_for_length(0) == discord.Color.red()
        assert _color_for_length(9) == discord.Color.red()


class TestPickLength:
    """Взвешенный выбор длины по корзинам."""

    def test_passes_weights_to_random_choices(self):
        buckets = [
            PenisLengthBucket(min_length=0, max_length=9, weight=37.5),
            PenisLengthBucket(min_length=25, max_length=30, weight=5.0),
        ]
        with (
            patch("utils.penis_utils.random.choices", return_value=[buckets[1]]) as choices_mock,
            patch("utils.penis_utils.random.randint", return_value=27) as randint_mock,
        ):
            result = _pick_length(buckets)

        assert result == 27
        assert choices_mock.call_args.kwargs["weights"] == [37.5, 5.0]
        randint_mock.assert_called_once_with(25, 30)

    def test_result_within_selected_bucket_bounds(self):
        buckets = [PenisLengthBucket(min_length=20, max_length=24, weight=20.0)]
        for _ in range(100):
            length = _pick_length(buckets)
            assert 20 <= length <= 24


@pytest.mark.parametrize("note", [None, "", "нюанс"])
def test_compact_result(note):
    text = game._result("<@42>", "1 см", "8=D", note)
    expected = "<@42>　**1 см**\n8=D"
    assert text == (expected + "\nнюанс" if note else expected)


def test_multiline_preserves_spaces():
    assert game._result("<@1>", "8 см", " D\n ║\n 8") == "<@1>　**8 см**\n\u2007D\n\u2007║\n\u20078"


def test_remaining_anomaly_weights():
    with (
        patch("utils.penis_utils.random.randrange", return_value=2),
        patch("utils.penis_utils.random.choices", return_value=["vertical"]) as choices,
    ):
        assert game._roll(PenisConfig(), 42).kind == "vertical"
    assert choices.call_args.args[0] == list(game._ANOMALIES)
    assert "biblical" not in game._ANOMALIES
    assert choices.call_args.kwargs["weights"] == [74, 10, 10, 5, 1]


class TestMeasurePenisNotFound:
    """Поведение для пользователей из not_found_user_ids."""

    @pytest.mark.asyncio
    async def test_target_in_not_found_list(self):
        ctx = _make_ctx(author_id=1)
        target = _make_user(user_id=999)
        settings = _settings_mock(not_found_user_ids=[999, 888])
        with patch("config.settings.get_settings", return_value=settings):
            await measure_penis(ctx, target)
        ctx.send.assert_awaited_once_with("ошибка, пенис не найден")

    @pytest.mark.asyncio
    async def test_self_in_not_found_list(self):
        ctx = _make_ctx(author_id=999)
        settings = _settings_mock(not_found_user_ids=[999])
        with patch("config.settings.get_settings", return_value=settings):
            await measure_penis(ctx, None)
        ctx.send.assert_awaited_once_with("ошибка, пенис не найден")

    @pytest.mark.asyncio
    async def test_uses_configured_not_found_text(self):
        ctx = _make_ctx(author_id=1)
        target = _make_user(user_id=42)
        settings = _settings_mock(not_found_user_ids=[42], not_found_text="кастомное сообщение")
        with patch("config.settings.get_settings", return_value=settings):
            await measure_penis(ctx, target)
        ctx.send.assert_awaited_once_with("кастомное сообщение")


class TestBuildPenisCard:
    @pytest.mark.parametrize(
        ("length", "color"),
        [(20, discord.Color.green()), (12, discord.Color.gold()), (3, discord.Color.red())],
    )
    def test_accent_follows_length(self, length, color):
        assert build_penis_card(mention="<@1>", art="8D", length=length).color == color

    def test_classic_embed(self):
        card = build_penis_card(mention="<@1>", art="8=======D", length=7)
        assert isinstance(card, discord.Embed)
        assert card.title == "Измеритель пениса"
        assert card.description == "<@1>, твой пенис\n8=======D"
        assert card.to_dict()["fields"] == [{"name": "Длина", "value": "7 см", "inline": True}]


class TestMeasurePenisNormal:
    """Обычное поведение измерения с эмбедом."""

    @pytest.mark.asyncio
    async def test_self_measurement_sends_card(self):
        ctx = _make_ctx(author_id=1)
        settings = _settings_mock()
        with patch("config.settings.get_settings", return_value=settings):
            await measure_penis(ctx, None)

        ctx.send.assert_awaited_once()
        assert "view" not in ctx.send.await_args.kwargs
        embed = ctx.send.await_args.kwargs["embed"]
        assert embed.description == "<@1>, твой пенис\n8=====D"

    @pytest.mark.asyncio
    async def test_other_measurement_sends_card_with_target(self):
        ctx = _make_ctx(author_id=1)
        target = _make_user(user_id=2)
        settings = _settings_mock()
        with patch("config.settings.get_settings", return_value=settings):
            await measure_penis(ctx, target)

        embed = ctx.send.await_args.kwargs["embed"]
        assert embed.description == "Пенис <@2>\n8=====D"

    @pytest.mark.asyncio
    async def test_length_present_in_card(self):
        ctx = _make_ctx(author_id=1)
        settings = _settings_mock(length=7)
        with patch("config.settings.get_settings", return_value=settings):
            await measure_penis(ctx, None)
        embed = ctx.send.await_args.kwargs["embed"]
        assert embed.fields[0].value == "7 см"


class TestMeasurePenisNuance:
    """Шанс на дописывание nuance_text."""

    @pytest.mark.asyncio
    async def test_no_nuance_when_random_above_chance(self):
        ctx = _make_ctx(author_id=1)
        settings = _settings_mock(nuance_chance=0.10)
        with (
            patch("config.settings.get_settings", return_value=settings),
            patch("utils.penis_utils.random.random", return_value=0.5),  # > 0.10
        ):
            await measure_penis(ctx, None)
        embed = ctx.send.await_args.kwargs["embed"]
        assert "нюанс" not in embed.description

    @pytest.mark.asyncio
    async def test_nuance_appended_when_random_below_chance(self):
        ctx = _make_ctx(author_id=1)
        settings = _settings_mock(nuance_chance=0.10, nuance_text="это у тебя в жопе")
        with (
            patch("config.settings.get_settings", return_value=settings),
            patch("utils.penis_utils.random.random", return_value=0.05),  # < 0.10
        ):
            await measure_penis(ctx, None)
        embed = ctx.send.await_args.kwargs["embed"]
        assert "это у тебя в жопе" in embed.description

    @pytest.mark.asyncio
    async def test_nuance_chance_zero_never_triggers(self):
        ctx = _make_ctx(author_id=1)
        settings = _settings_mock(nuance_chance=0.0, nuance_text="нюанс")
        with (
            patch("config.settings.get_settings", return_value=settings),
            patch("utils.penis_utils.random.random", return_value=0.0),  # >= 0.0 → не сработает
        ):
            await measure_penis(ctx, None)
        embed = ctx.send.await_args.kwargs["embed"]
        assert "нюанс" not in embed.description

    @pytest.mark.asyncio
    async def test_not_found_takes_priority_over_nuance(self):
        ctx = _make_ctx(author_id=42)
        settings = _settings_mock(
            nuance_chance=1.0, not_found_user_ids=[42], not_found_text="не найден"
        )
        with patch("config.settings.get_settings", return_value=settings):
            await measure_penis(ctx, None)
        ctx.send.assert_awaited_once_with("не найден")


@pytest.mark.parametrize(
    ("event", "kind"),
    [
        (0, "missing"),
        (1, "missing"),
        (2, "meter"),
        (3, "reverse"),
        (9, "reverse"),
        (10, "normal"),
        (99, "normal"),
    ],
)
def test_roll_boundaries(event, kind):
    cfg = PenisConfig(nuance_chance=0)
    with (
        patch("utils.penis_utils.random.randrange", return_value=event),
        patch("utils.penis_utils.random.choices", return_value=["meter"]),
        patch("utils.penis_utils._pick_length", return_value=10),
        patch("utils.penis_utils._mutation", return_value="reverse"),
    ):
        result = game._roll(cfg, 1)
    assert result.kind == kind
    assert (result.length is None) == (kind in {"missing", "meter"})


def test_forced_missing_never_rolls():
    with patch("utils.penis_utils.random.randrange", side_effect=AssertionError):
        assert game._roll(PenisConfig(not_found_user_ids=[1]), 1) == Roll(None, "forced")


@pytest.mark.parametrize("kind", list(game._ANOMALIES))
def test_special_cards(kind):
    ctx = _make_ctx()
    card = game._card(ctx.author, Roll(None, kind), PenisConfig())
    assert card.fields[0].value == game._ANOMALIES[kind][1]
    assert "`" not in card.description
    assert len(card) < 500


@pytest.mark.parametrize("n", [0, 3, 4, 7, 8, 30])
def test_shapes_fit_length(n):
    with patch("utils.penis_utils.random.choice", side_effect=lambda choices: choices[-1]) as pick:
        game._mutation(n)
    for kind in pick.call_args.args[0]:
        assert game._shape(n, kind) and len(game._shape(n, kind)) < 160
    assert len(pick.call_args.args[0]) == (2 if n < 4 else 6 if n < 8 else 10)


async def test_late_nuance_edits_only_one_card(stats):
    c = _make_ctx()
    c.send.return_value.edit = AsyncMock()
    settings = _settings_mock()
    settings.fun.penis.delayed_chance = 0.2
    settings.fun.penis.cheek_text = PenisConfig().cheek_text
    with (
        patch("config.settings.get_settings", return_value=settings),
        patch("utils.penis_utils._roll", return_value=Roll(14, "normal", "cheek")),
        patch("utils.penis_utils.random.random", return_value=0),
        patch("utils.penis_utils.asyncio.sleep", new_callable=AsyncMock) as delay,
    ):
        await measure_penis(c)
    assert 3 <= delay.await_args.args[0] <= 5
    assert "нюанс" not in c.send.await_args.kwargs["embed"].description
    assert "за щекой" in c.send.return_value.edit.await_args.kwargs["embed"].description
    assert c.send.await_count == stats.record.await_count == 1


async def test_deleted_card_does_not_repeat_result(stats):
    c = _make_ctx()
    c.send.return_value.edit = AsyncMock(
        side_effect=discord.NotFound(MagicMock(status=404), "gone")
    )
    cfg = PenisConfig(delayed_chance=1)
    with (
        patch("config.settings.get_settings") as settings,
        patch("utils.penis_utils._roll", return_value=Roll(10, "normal", "back")),
        patch("utils.penis_utils.asyncio.sleep", new_callable=AsyncMock),
    ):
        settings.return_value.fun.penis = cfg
        await measure_penis(c)
    assert (
        c.send.await_count == c.send.return_value.edit.await_count == stats.record.await_count == 1
    )


async def test_unavailable_ping_is_not_recorded(stats):
    c = _make_ctx()
    c.bot.user = _make_user(20)
    c.author.voice = None
    c.bot.latency = float("nan")
    with patch("utils.penis_utils.safe_send_error") as error:
        await measure_penis(c, c.bot.user)
    error.assert_awaited_once()
    c.send.assert_not_awaited()
    stats.record.assert_not_awaited()


async def test_random_absence_uses_original_text_without_nuance(stats):
    c = _make_ctx()
    with patch("config.settings.get_settings") as settings:
        settings.return_value.fun.penis = PenisConfig(
            missing_percent=100, mutation_percent=0, anomaly_percent=0, nuance_chance=1
        )
        await measure_penis(c)
    c.send.assert_awaited_once_with("ошибка, пенис не найден")
    stats.record.assert_awaited_once_with(1, {1: Roll(None, "missing")})


async def test_no_stats_for_failed_send(stats):
    c = _make_ctx()
    c.send.side_effect = RuntimeError()
    with pytest.raises(RuntimeError):
        await measure_penis(c)
    stats.record.assert_not_awaited()


async def test_bot_ping_is_bounded(stats):
    c = _make_ctx()
    c.bot.user = _make_user(20)
    c.author.voice = None
    for ping, expected in [(0.047, "4,7 см"), (13.234, "1323,4 см")]:
        c.bot.latency = ping
        await measure_penis(c, c.bot.user)
        card = c.send.await_args.kwargs["embed"]
        assert card.fields[0].value == expected and len(card) < 180
        assert card.footer.text == f"Пинг: {round(ping * 1000)} мс"
        assert card.description.startswith("Пенис <@20>")
    stats.record.assert_awaited_with(1, {})


def _voice():
    ctx = _make_ctx()
    ctx.bot.user = _make_user(10)
    channel = MagicMock(spec=discord.VoiceChannel, id=123)
    channel.name = "Room"
    channel.guild = ctx.guild
    channel.overwrites = {}
    ctx.author.voice.channel = channel
    channel.members = [_make_user(i) for i in [1, 2, 3, 10]]
    for m in channel.members:
        m.bot = m.id == 10
        m.name = "user"
        m.roles = []
    return ctx, channel


async def test_group_only_in_public_and_per_channel_cooldown(stats):
    ctx, channel = _voice()
    cfg = PenisConfig(not_found_user_ids=[3], nuance_chance=0, missing_percent=0)
    with (
        patch("utils.penis_utils.safe_send_error") as error,
        patch("utils.penis_utils._pick_length", return_value=9),
        patch("config.settings.get_settings") as settings,
    ):
        settings.return_value.fun.penis = cfg
        channel.overwrites = {1: discord.PermissionOverwrite(connect=False)}
        await measure_penis(ctx, ctx.bot.user)
        ctx.send.assert_not_awaited()
        channel.overwrites = {}
        await measure_penis(ctx, ctx.bot.user)
        await measure_penis(ctx, ctx.bot.user)
        assert error.await_count == 2
        text = joined_text(ctx.send.await_args.kwargs["view"])
        assert "18 см" in text and "не обнаружен" in text and "<@10>" not in text
        assert ctx.send.await_args.kwargs["allowed_mentions"].users is False
        assert ctx.send.await_count == stats.record.await_count == 1
        assert stats.record.await_args.kwargs["group"]
        await measure_penis(ctx)
        assert ctx.send.await_count == 2


async def test_group_send_error_does_not_burn_cooldown(stats):
    ctx, channel = _voice()
    ctx.send.side_effect = RuntimeError("discord")
    with pytest.raises(RuntimeError):
        await measure_penis(ctx, ctx.bot.user)
    assert channel.id not in game._group_until
    stats.record.assert_not_awaited()


def test_group_nuance_excluded_from_medal_not_average():
    cfg = PenisConfig()
    view = game._group_cards("test", {1: Roll(30, nuance="back"), 2: Roll(2)}, cfg)[0]
    assert joined_text(view).startswith("🔊 **test** · 2 чел.")
    assert "🥇 <@2>　**2 см**\n8==D" in joined_text(view)
    assert "Измеритель пениса" not in joined_text(view) and "`" not in joined_text(view)
    assert "🥇 <@2>" in joined_text(view) and "Средний: 16 см" in joined_text(view)
    large = game._group_cards("test", {i: Roll(30, nuance="cheek") for i in range(200)}, cfg)
    assert len(large) > 1 and all(v.content_length() <= 4000 for v in large)


def test_invalid_probabilities_and_lengths():
    with pytest.raises(ValueError):
        PenisConfig(missing_percent=95)
    with pytest.raises(ValueError):
        PenisConfig(length_buckets=[PenisLengthBucket(min_length=0, max_length=31, weight=1)])
