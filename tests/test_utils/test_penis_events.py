"""Временные состояния и цепочки /penis без сети и записи рабочих данных."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from config.settings import PenisConfig
from utils import penis_utils as game
from utils.penis_events import CURSES, Chain, Player, Room, Source
from utils.penis_stats import Roll


@pytest.fixture
def cfg(monkeypatch):
    cfg = PenisConfig(
        delayed_chance=0,
        curse_chance=0,
        vanish_chance=0,
        cut_chance=0,
        infection_chance=0,
        dry_chance=0,
        return_chance=0,
    )
    monkeypatch.setattr(
        "config.settings.get_settings", lambda: SimpleNamespace(fun=SimpleNamespace(penis=cfg))
    )
    monkeypatch.setattr(game, "_players", {})
    monkeypatch.setattr(game, "_rooms", {})
    monkeypatch.setattr(game, "_group_until", {})
    monkeypatch.setattr(game, "_stats", SimpleNamespace(record=AsyncMock()))
    monkeypatch.setattr(game, "_rng", MagicMock(random=MagicMock(return_value=0.8)))
    return cfg


def ctx(uid, channel=10):
    c = MagicMock()
    c.author = SimpleNamespace(id=uid, mention=f"<@{uid}>")
    c.channel.id = channel
    c.channel.fetch_message = AsyncMock(
        return_value=SimpleNamespace(jump_url="https://discord.com/channels/1/10/22")
    )
    c.interaction = None
    c.send = AsyncMock()
    c.send.return_value.id = 22
    c.send.return_value.edit = AsyncMock()
    return c


def output(c):
    call = c.send.await_args
    if call.args:
        return call.args[0]
    embed = call.kwargs["embed"]
    return "\n".join([embed.description, embed.fields[0].value, embed.footer.text or ""])


@pytest.mark.parametrize(
    ("kind", "final"), [("back", "ты раздал всем в жопу"), ("cheek", "ты раздал всем в рот")]
)
async def test_chain_only_distinct_people_and_random_final(cfg, kind, final):
    cfg.infection_chance = 1
    game._rng.randint.return_value = 2
    with patch.object(game, "_roll", return_value=Roll(10, nuance=kind)):
        await game.measure_penis(ctx(1))
    game._rng.randint.assert_called_once_with(2, 4)
    with patch.object(game, "_roll", return_value=Roll(11)):
        for uid, channel, infected in [
            (1, 10, False),
            (2, 20, False),
            (2, 10, True),
            (2, 10, False),
            (3, 10, True),
        ]:
            c = ctx(uid, channel)
            await game.measure_penis(c)
            assert ("но есть нюанс" in output(c)) is infected
        a, b = ctx(4), ctx(5)
        await asyncio.gather(game.measure_penis(a), game.measure_penis(b))
        assert sum(final in output(c) for c in (a, b)) == 1
        assert not game._rooms[10].chain


async def test_failed_send_cannot_consume_chain(cfg):
    game._rooms[10] = Room(chain=Chain("back", 0, {1}, game.time.monotonic() + 300))
    c = ctx(2)
    c.send.side_effect = RuntimeError()
    with patch.object(game, "_roll", return_value=Roll(5)), pytest.raises(RuntimeError):
        await game.measure_penis(c)
    assert game._rooms[10].chain.seen == {1}
    game._stats.record.assert_not_awaited()


@pytest.mark.parametrize(
    ("uid", "kind", "label"),
    [
        (1, "back", "достал"),
        (2, "cheek", "ты знаешь у кого он за щекой"),
        (3, "back", "ты знаешь в чьей он жопе"),
    ],
)
async def test_matching_size_consumes_link_once(cfg, uid, kind, label):
    with patch.object(game, "_roll", return_value=Roll(17, nuance=kind)):
        await game.measure_penis(ctx(1))
    c = ctx(uid)
    with patch.object(game, "_roll", return_value=Roll(17)):
        await game.measure_penis(c)
        assert f"[{label}](https://discord.com/channels/1/10/22)" in output(c)
        await game.measure_penis(c)
        assert label not in output(c)
        c.channel.fetch_message.assert_awaited_once_with(22)


async def test_deleted_source_is_ignored(cfg):
    game._rooms[10] = Room(links={9: Source(7, 2, "back", game.time.monotonic() + 60)})
    c = ctx(1)
    c.channel.fetch_message.side_effect = discord.NotFound(MagicMock(status=404), "gone")
    with patch.object(game, "_roll", return_value=Roll(9)):
        await game.measure_penis(c)
    assert "https" not in output(c)


def test_expiry_and_no_reinfection(cfg):
    r = Room()
    cfg.infection_chance = 1
    r.remember(1, Roll(9, nuance="cheek", events=("infected",)), 1, 100, cfg, game._rng)
    assert r.chain is None
    r.remember(1, Roll(10, nuance="back"), 2, 100, cfg, game._rng)
    r.expire(400)
    assert r.chain is None and len(r.links) == 2
    r.expire(1900)
    assert not r.links


def test_spam_only_inside_rolling_minute_and_immunity(cfg):
    cfg.dry_chance = 0.04
    game._rng.random.return_value = 0.02
    game._rng.choice.return_value = 300
    p = Player()
    for now in [0, 20, 40, 60]:
        assert p.own(Roll(4), now, cfg, game._rng) == Roll(4)
    assert p.own(Roll(4), 61, cfg, game._rng).kind == "dried"
    assert p.apply(Roll(30), 62, game._rng).kind == "dry"
    assert p.own(Roll(7), 360, cfg, game._rng).kind == "dry"
    assert p.own(Roll(7), 361, cfg, game._rng) == Roll(1, "regrown")
    assert all(p.own(Roll(4), t, cfg, game._rng) == Roll(4) for t in range(362, 385))


@pytest.mark.parametrize("curse", CURSES)
def test_curses_only_trigger_on_self_and_expire(cfg, curse):
    cfg.curse_chance = 1
    game._rng.choice.side_effect = lambda options: curse if options is CURSES else options[0]
    game._rng.randint.side_effect = lambda a, b: a
    p = Player()
    assert p.apply(Roll(14), 0, game._rng) == Roll(14)
    r = p.own(Roll(14), 1, cfg, game._rng)
    assert p.effect == curse and p.until == 301 and r.events == ("curse_" + curse,)
    if curse in {"fixed", "binary", "quantum", "micro", "giant"}:
        assert p.apply(Roll(6), 2, game._rng).length == r.length
    assert p.own(Roll(None, "forced"), 2, cfg, game._rng).kind == "forced"
    assert p.own(Roll(8), 301, cfg, game._rng) == Roll(8)


async def test_counter_and_return(cfg):
    c = ctx(1)
    with patch.object(game, "_roll", return_value=Roll(9)):
        for i in range(5):
            await game.measure_penis(c)
            assert ("попытка №5" in output(c)) == (i == 4)
    cfg.return_chance = 1
    with patch.object(game, "_roll", return_value=Roll(9, nuance="back")):
        await game.measure_penis(c, ctx(2).author)
        assert "у <@1> в жопе" in output(c)
        assert 2 not in game._players
        assert not game._rooms[10].links


async def test_cut_edits_and_limits_only_owner(cfg):
    cfg.cut_chance = 1
    c = ctx(1)
    with (
        patch.object(game, "_roll", return_value=Roll(17)),
        patch("utils.penis_utils.asyncio.sleep", new_callable=AsyncMock),
    ):
        await game.measure_penis(c)
        assert "17 см" in output(c)
        edits = c.send.return_value.edit.await_args_list
        assert "✂️" in edits[0].kwargs["embed"].description
        assert edits[1].kwargs["embed"].fields[0].value == "8 см"
        await game.measure_penis(c)
        assert "8 см" in output(c)
        assert game._stats.record.await_count == 2


def test_double_zero_overload_and_vanish(cfg):
    game._rng.choice.return_value = 300
    p = Player()
    assert p.own(Roll(0), 100, cfg, game._rng).length == 0
    assert "double_zero" in p.own(Roll(0), 101, cfg, game._rng).events
    game._rng.random.return_value = 0.01
    assert "overload" in Player(large=3).own(Roll(5), 103, cfg, game._rng).events
    cfg.vanish_chance = 1
    assert "vanish" in Player().own(Roll(5), 103, cfg, game._rng).events


async def test_collective_preserves_exceptions(cfg):
    cfg.collective_chance = 1
    c = ctx(1)
    channel = MagicMock(id=42, overwrites={})
    channel.name = "Room"
    channel.members = [SimpleNamespace(id=i, bot=False, name="u", roles=[]) for i in [1, 2, 3]]
    with (
        patch.object(game, "public_voice", return_value=True),
        patch.object(game, "_roll", side_effect=[Roll(3), Roll(None, "forced"), Roll(20)]),
        patch.object(game, "_pick_length", return_value=9),
    ):
        await game._group(c, channel, cfg)
    rolls = game._stats.record.await_args.args[1]
    assert [r.length for r in rolls.values()] == [9, None, 9]
    assert rolls[1].events == ("shared",)


def test_shrink_and_recovery(cfg):
    game._rng.choice.return_value = 300
    p = Player(effect="shrink", value=4, until=200)
    game._rng.randint.return_value = 2
    assert [p.own(Roll(9), i, cfg, game._rng).length for i in [1, 2]] == [2, 0]
    assert p.own(Roll(9), 3, cfg, game._rng).kind == "dried"
    assert Player(effect="shrink", value=5, until=100).own(Roll(9), 210, cfg, game._rng) == Roll(9)
