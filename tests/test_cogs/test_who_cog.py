"""Проверки личного меню, видимости и срока действия статусов."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.help import HelpEntry, HelpView
from cogs.who import Availability, FreeModal, WhoCog, WhoView, _deadline, _pages, setup
from utils.room import open_parties, panel_url, plain_label
from utils.time_utils import MOSCOW_TZ
from utils.ui.testing import joined_text


def member(guild, uid, name, game=None):
    user = MagicMock(
        spec=discord.Member, id=uid, guild=guild, bot=False, roles=[], status=discord.Status.online
    )
    user.display_name = user.name = name
    user.activities = [discord.Game(game)] if game else []
    return user


@pytest.fixture
def room():
    guild = MagicMock(
        spec=discord.Guild, id=99, voice_channels=[], afk_channel=None, voice_client=None
    )
    viewer = member(guild, 1, "Лис")
    guild.members = [viewer]
    guild.get_channel.return_value = None
    client = MagicMock()
    who = WhoCog(client)
    cogs = {"WhoCog": who}
    client.get_cog.side_effect = cogs.get
    inter = MagicMock(spec=discord.Interaction, user=viewer, guild=guild, client=client)
    inter.response = AsyncMock()
    inter.response.is_done = MagicMock(return_value=False)
    inter.original_response = AsyncMock()
    return SimpleNamespace(bot=client, viewer=viewer, guild=guild, cogs=cogs, who=who, inter=inter)


def button(view, label):
    return next(x for x in view.walk_children() if getattr(x, "label", None) == label)


def home(r):
    catalog = {
        "Профиль и статистика": (HelpEntry("profile", "Профиль", command_id=123),),
        "Сборы": (HelpEntry("who", "Кто"), HelpEntry("party", "Сбор")),
        "Музыка": tuple(HelpEntry(k, k) for k in ["play", "queue", "nowplaying"]),
        "Развлечения": tuple(HelpEntry(k, k) for k in ["tyan", "quote"]),
    }
    return HelpView(owner_id=1, catalog=catalog, member=r.viewer, bot=r.bot)


def test_who_shows_only_games_and_joinable_voice(room):
    g = room.guild
    one = member(g, 2, "Аня", "Dota 2")
    two = member(g, 3, "Боря", "Dota 2")
    bot = member(g, 4, "Робот", "Секрет")
    bot.bot = True
    hidden = member(g, 5, "Тень", "Секрет")
    hidden.status = discord.Status.offline
    listener = member(g, 6, "Слушатель")
    listener.activities = [discord.CustomActivity("Личный статус")]
    g.members.extend([one, two, bot, hidden, listener])
    for uid, view, connect in [
        (8, True, True),
        (9, False, True),
        (10, True, False),
        (11, True, True),
    ]:
        channel = MagicMock(
            id=uid, mention=f"<#{uid}>", members=[one, bot] if uid == 8 else [hidden]
        )
        channel.permissions_for.return_value = SimpleNamespace(view_channel=view, connect=connect)
        g.voice_channels.append(channel)
    g.afk_channel = g.voice_channels[-1]
    text = _pages(room.viewer, {}, [])[0]
    assert "Dota 2 · 2" in text and "Аня · Боря" in text
    assert "<#8>" in text
    assert not any(
        w in text for w in ("Тень", "Секрет", "Робот", "Личный статус", "<#9>", "<#10>", "<#11>")
    )
    g.voice_channels[0].permissions_for.return_value.connect = False
    assert "<#8>" not in _pages(room.viewer, {}, [])[0]


def test_label_does_not_inject_mentions_or_links():
    name = plain_label("**<@123>**\n[Ник](https://example.com)")
    assert "<@" not in name and "https:" not in name and "\n" not in name
    assert plain_label("А" * 100, 10).endswith("…")


@pytest.mark.parametrize(
    ("value", "hours"), [("23:30", 1), ("00:30", 2), ("10:30", 12), ("1:30", 3)]
)
def test_midnight(value, hours):
    now = datetime(2026, 12, 31, 22, 30, tzinfo=MOSCOW_TZ)
    assert _deadline(value, now) == now + timedelta(hours=hours)


@pytest.mark.parametrize("value", ["24:30", "10:60", "22:30", "10:31", "oops", "9:1", "-1:20", ""])
def test_reject_bad_deadline(value):
    with pytest.raises(ValueError):
        _deadline(value, datetime(2026, 12, 31, 22, 30, tzinfo=MOSCOW_TZ))


async def test_open_private_set_refresh_and_clear(room):
    r = room
    await r.who.who.callback(r.who, r.inter)
    sent = r.inter.response.send_message.await_args.kwargs
    assert sent["ephemeral"] and sent["allowed_mentions"].everyone is False
    view = sent["view"]
    assert "Пока тихо" in joined_text(view)
    await button(view, "Я свободен").callback(r.inter)
    modal = r.inter.response.send_modal.await_args.args[0]
    assert isinstance(modal, FreeModal)
    deadline = (datetime.now(MOSCOW_TZ) + timedelta(hours=2)).strftime("%H:%M")
    modal.until._value = deadline
    modal.game._value = "Dota 2"
    await modal.on_submit(r.inter)
    assert r.who.free[1].game == "Dota 2"
    assert "Свободны" in joined_text(view)
    assert "Лис · Dota 2" in joined_text(view)
    assert FreeModal(view).game.default == "Dota 2"
    await button(view, "Снять статус").callback(r.inter)
    assert not r.who.free and not r.who._timers
    r.guild.members.append(member(r.guild, 2, "Новый", "CS2"))
    await button(view, "Обновить").callback(r.inter)
    assert "CS2" in joined_text(view)
    await view.on_timeout()
    assert "устарел" in joined_text(view)
    view.message.edit.assert_awaited_once()


async def test_only_owner_and_no_overwrite_on_error(room):
    r = room
    v = WhoView(r.who, 1)
    v.render(r.viewer)
    modal = FreeModal(v)
    with patch("cogs.who.safe_send_error") as err:
        modal.until._value = "45:00"
        await modal.on_submit(r.inter)
        assert not r.who.free
        r.inter.user = member(r.guild, 2, "Друг")
        assert not await v.interaction_check(r.inter)
        await modal.on_submit(r.inter)
        assert err.await_count == 3 and not r.who.free
        r.inter.user = r.viewer
        r.cogs.clear()
        assert not await v.interaction_check(r.inter)


async def test_renew_expire_leave_and_shutdown(room):
    who = room.who

    def soon(delay):
        return Availability(datetime.now(MOSCOW_TZ) + timedelta(seconds=delay), "")

    who.set_free(1, soon(3600))
    first = who._timers[1]
    who.set_free(1, soon(0.02))
    assert first.cancelled()
    async with asyncio.timeout(2):
        while who.free:
            await asyncio.sleep(0.01)
    assert not who._timers
    who.set_free(1, soon(60))
    await who.on_member_remove(room.viewer)
    assert not who.free
    who.set_free(1, soon(60))
    await who.cog_unload()
    assert not who.free and not who._timers


async def test_long_roster_and_page_clamping(room):
    room.guild.members = [member(room.guild, i, "я" * 31, f"Игра {i}") for i in range(160)]
    view = WhoView(room.who, 1)
    view.render(room.viewer)
    assert view.content_length() < 4000
    assert button(view, "Назад").disabled
    await button(view, "Дальше").callback(room.inter)
    assert view.page == 1
    room.guild.members = [room.viewer]
    await button(view, "Обновить").callback(room.inter)
    assert view.page == 0 and "Пока тихо" in joined_text(view)


async def test_home_shortcuts_and_role_visibility(room):
    r = room
    channel = MagicMock()
    r.guild.get_channel.return_value = channel
    permissions = SimpleNamespace(view_channel=True, read_message_history=True)
    channel.permissions_for.return_value = permissions
    r.cogs["RoleReactionCog"] = SimpleNamespace(message_cache={99: (22, 33)})
    view = home(r)
    assert button(view, "Выбрать роли").url == "https://discord.com/channels/99/22/33"
    assert "</profile:123>" in joined_text(view)
    assert len(view.to_components()[0]["components"]) <= 10
    assert view.total_children_count <= 40
    permissions.read_message_history = False
    assert panel_url(r.viewer, 22, 33) is None
    assert "Выбрать роли" not in str(home(r).to_components())
    r.cogs["ProfileCog"] = SimpleNamespace(send_from_interaction=AsyncMock())
    for label, expected in [("Мой профиль", False), ("Аккаунты", True)]:
        await button(view, label).callback(r.inter)
        assert r.cogs["ProfileCog"].send_from_interaction.await_args.kwargs == {
            "ephemeral": True,
            "accounts": expected,
        }
    await button(view, "Кто играет?").callback(r.inter)
    assert isinstance(r.inter.response.send_message.await_args.kwargs["view"], WhoView)
    with patch("cogs.help.safe_send_error") as err:
        await button(view, "Очередь").callback(r.inter)
        err.assert_awaited_once()


async def test_parties_check_visibility_order_and_use_same_form(room):
    r = room
    now = datetime.now(MOSCOW_TZ)

    def party(i):
        return SimpleNamespace(
            id=str(i),
            channel_id=i,
            public_message_id=i + 10,
            deadline=now + timedelta(minutes=i),
            guild_id=99,
            role_id=i,
            count=5,
            ready=[1, 2],
            finalized=False,
        )

    cog = MagicMock()
    cog.open_setup = AsyncMock()
    cog.manager.all_active.return_value = [party(i) for i in (4, 3, 2, 1, 0, -1)]
    r.cogs["PartyCog"] = cog

    def access(i):
        return SimpleNamespace(
            permissions_for=lambda _: SimpleNamespace(
                view_channel=i != 3, read_message_history=i != 2
            )
        )

    r.guild.get_channel.side_effect = access
    r.guild.get_role.side_effect = lambda i: SimpleNamespace(name=f"Роль{i}")
    rows = open_parties(r.bot, r.viewer)
    assert len(rows) == 2 and "Роль1" in rows[0] and "Роль4" in rows[1]
    for view in [home(r), WhoView(r.who, 1)]:
        if isinstance(view, WhoView):
            view.render(r.viewer)
        assert "Роль3" not in joined_text(view)
        await button(
            view, "Создать сбор" if isinstance(view, HelpView) else "Собрать пати"
        ).callback(r.inter)
    assert cog.open_setup.await_count == 2
    cog.ensure_available.side_effect = RuntimeError()
    assert open_parties(r.bot, r.viewer) == []


async def test_setup(room):
    room.bot.add_cog = AsyncMock()
    await setup(room.bot)
    assert isinstance(room.bot.add_cog.await_args.args[0], WhoCog)


async def test_queue_and_player_links_require_visibility(room):
    from utils.music import MusicPlayer

    player = MagicMock(spec=MusicPlayer, channel=MagicMock(spec=discord.VoiceChannel))
    room.guild.voice_client = player
    room.bot.settings.music.lavalink.queue_page_size = 10
    player.current = None
    player.queue = []
    player.now_playing_message = SimpleNamespace(channel=SimpleNamespace(id=22), id=33)
    room.guild.get_channel.return_value = MagicMock()
    room.guild.get_channel.return_value.permissions_for.return_value.view_channel = True
    room.guild.get_channel.return_value.permissions_for.return_value.read_message_history = True
    player.channel.permissions_for.return_value.view_channel = True
    view = home(room)
    assert button(view, "Открыть плеер").url.endswith("/99/22/33")
    player.channel.permissions_for.return_value.view_channel = False
    assert "Открыть плеер" not in str(home(room).to_components())
    with patch("cogs.help.safe_send_error") as error:
        await button(view, "Очередь").callback(room.inter)
        error.assert_awaited_once()
    player.channel.permissions_for.return_value.view_channel = True
    player.queue = [MagicMock(title="Пример", length=60000, uri="https://example.org")]
    await button(view, "Очередь").callback(room.inter)
    assert room.inter.response.send_message.await_args.kwargs["ephemeral"] is True


async def test_who_registered_for_guild_only():
    from discord.ext import commands

    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    await setup(bot)
    assert bot.tree.get_command("who").guild_only
    assert bot.get_command("who") is None
    await bot.remove_cog("WhoCog")
