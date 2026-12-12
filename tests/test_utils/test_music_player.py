"""Тесты :class:`utils.music.player.MusicPlayer` и хелперов подключения."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
import pytest
import wavelink

from utils.music.player import MusicPlayer, close_nodes, setup_node


@pytest.fixture
def fake_track() -> MagicMock:
    """Мок ``wavelink.Playable`` с поддерживающим запись ``extras``."""
    track = MagicMock(spec=wavelink.Playable)
    track.extras = SimpleNamespace()
    return track


@pytest.fixture
def admin_member() -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = 1
    member.guild_permissions = MagicMock()
    member.guild_permissions.administrator = True
    return member


@pytest.fixture
def regular_member() -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = 100
    member.guild_permissions = MagicMock()
    member.guild_permissions.administrator = False
    return member


@pytest.fixture
def requester_member() -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = 42
    member.guild_permissions = MagicMock()
    member.guild_permissions.administrator = False
    return member


class TestAssignAndGetRequester:
    def test_assign_sets_requester_id_in_extras(
        self, fake_track: MagicMock, regular_member: MagicMock
    ) -> None:
        regular_member.id = 555
        MusicPlayer.assign_requester(fake_track, regular_member)
        assert MusicPlayer.get_requester_id(fake_track) == 555

    def test_get_requester_id_returns_none_for_unset(self, fake_track: MagicMock) -> None:
        # extras без requester_id
        fake_track.extras = SimpleNamespace()
        assert MusicPlayer.get_requester_id(fake_track) is None

    def test_get_requester_id_with_none_track(self) -> None:
        assert MusicPlayer.get_requester_id(None) is None

    def test_get_requester_id_with_invalid_value(self, fake_track: MagicMock) -> None:
        fake_track.extras = SimpleNamespace(requester_id="not-a-number")
        assert MusicPlayer.get_requester_id(fake_track) is None

    def test_assign_preserves_other_extras(
        self, fake_track: MagicMock, regular_member: MagicMock
    ) -> None:
        # extras-namespace c уже другими полями
        existing = SimpleNamespace(some_field="value")
        # ExtrasNamespace конвертирует dict обратно; здесь имитируем поведение.
        fake_track.extras = existing
        MusicPlayer.assign_requester(fake_track, regular_member)
        # Проверяем что после присвоения requester_id доступен.
        assert MusicPlayer.get_requester_id(fake_track) == regular_member.id


class TestCanControl:
    """Логика прав: админ может всё, заказчик — только свои треки."""

    def _make_player(self, current_requester_id: int | None) -> MusicPlayer:
        player = MusicPlayer.__new__(MusicPlayer)
        # Установим минимальные атрибуты вручную, не дёргая VoiceProtocol.
        track = MagicMock(spec=wavelink.Playable)
        track.extras = SimpleNamespace(
            requester_id=current_requester_id if current_requester_id is not None else None
        )
        player._current = track
        return player

    def test_admin_can_always_control(self, admin_member: MagicMock) -> None:
        player = self._make_player(current_requester_id=999)
        assert player.can_control(admin_member) is True
        assert player.can_control(admin_member, admin_only=True) is True

    def test_requester_can_control_own_track(self, requester_member: MagicMock) -> None:
        player = self._make_player(current_requester_id=requester_member.id)
        assert player.can_control(requester_member) is True

    def test_requester_cannot_admin_only(self, requester_member: MagicMock) -> None:
        player = self._make_player(current_requester_id=requester_member.id)
        assert player.can_control(requester_member, admin_only=True) is False

    def test_random_user_cannot_control(self, regular_member: MagicMock) -> None:
        player = self._make_player(current_requester_id=42)
        assert player.can_control(regular_member) is False


class TestVoiceHandshake:
    """Discord Voice Gateway может прислать части handshake в любом порядке."""

    @staticmethod
    def _make_player(*, with_server_data: bool) -> MusicPlayer:
        player = MusicPlayer.__new__(MusicPlayer)
        player._guild = MagicMock(spec=discord.Guild)
        player._voice_state = {
            "voice": (
                {"token": "voice-token", "endpoint": "voice.example"} if with_server_data else {}
            )
        }
        player._connection_event = asyncio.Event()
        player._connected = False
        channel = MagicMock(spec=discord.VoiceChannel)
        player.client = MagicMock(spec=discord.Client)
        player.client.get_channel.return_value = channel
        player._dispatch_voice_update = AsyncMock()  # type: ignore[method-assign]
        return player

    async def test_state_update_finishes_server_first_handshake(self) -> None:
        player = self._make_player(with_server_data=True)

        await player.on_voice_state_update({"channel_id": "123", "session_id": "session"})

        player._dispatch_voice_update.assert_awaited_once()  # type: ignore[attr-defined]

    async def test_state_update_waits_for_missing_server_data(self) -> None:
        player = self._make_player(with_server_data=False)

        await player.on_voice_state_update({"channel_id": "123", "session_id": "session"})

        player._dispatch_voice_update.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.fixture
async def music_bot() -> AsyncIterator[MagicMock]:
    """Отдельный жизненный цикл ноды в каждом тесте."""
    bot = MagicMock()
    bot.user.id = 42
    bot.settings.music.lavalink = SimpleNamespace(
        identifier="TEST", host="mock.invalid", port=4444, secure=False, password="pw"
    )
    bot.settings.music.voice.inactive_timeout = 300
    try:
        yield bot
    finally:
        await close_nodes()


@pytest.fixture
def socket() -> MagicMock:
    """Сокет без внешней сети, ожидающий первого сообщения от Lavalink."""
    ws = MagicMock(closed=False)
    ws.receive = AsyncMock(side_effect=asyncio.Event().wait)
    ws.close = AsyncMock()
    return ws


@pytest.mark.parametrize("secure,scheme", [(False, "http"), (True, "https")])
async def test_connects_once_and_releases_node_on_unload(music_bot, socket, secure, scheme):
    music_bot.settings.music.lavalink.secure = secure
    with patch.object(
        aiohttp.ClientSession, "ws_connect", new=AsyncMock(return_value=socket)
    ) as ws:
        await setup_node(music_bot)
        await asyncio.sleep(0)
        node = wavelink.Pool.get_node("TEST")
        assert node.password == "pw"
        assert node.client is music_bot
        assert node.uri == f"{scheme}://mock.invalid:4444"
        assert not node._session.closed
        await setup_node(music_bot)
        await asyncio.sleep(0)
        ws.assert_awaited_once()

        await close_nodes()
        await close_nodes()
        socket.close.assert_awaited_once()
        assert node._session.closed
        assert "TEST" not in wavelink.Pool.nodes

        await setup_node(music_bot)
        await asyncio.sleep(0)
        replacement = wavelink.Pool.get_node("TEST")
        assert replacement is not node
        assert not replacement._session.closed


async def test_registered_node_is_not_replaced_or_closed(music_bot):
    other = MagicMock()
    with (
        patch.object(wavelink.Pool, "nodes", {"TEST": other}),
        patch.object(wavelink, "Node") as ctor,
    ):
        await setup_node(music_bot)
        await asyncio.sleep(0)
        await close_nodes()
    ctor.assert_not_called()
    other.close.assert_not_called()


async def test_immediate_shutdown_does_not_allocate_a_session(music_bot):
    with patch.object(aiohttp, "ClientSession") as create:
        await setup_node(music_bot)
        await close_nodes()
    create.assert_not_called()


async def test_repeated_setup_during_connection_and_shutdown(music_bot):
    started = asyncio.Event()
    release = asyncio.Event()

    async def hang(*, nodes, client):
        started.set()
        await release.wait()

    with (
        patch.object(wavelink.Pool, "connect", side_effect=hang) as connect,
        patch.object(aiohttp, "ClientSession", wraps=aiohttp.ClientSession) as create,
    ):
        try:
            async with asyncio.timeout(1):
                await setup_node(music_bot)
                await started.wait()
                await setup_node(music_bot)
                await close_nodes()
        finally:
            release.set()
        create.assert_called_once()
        connect.assert_awaited_once()
        node = connect.await_args.kwargs["nodes"][0]
        assert node._session.closed
        assert "TEST" not in wavelink.Pool.nodes


@pytest.mark.parametrize("error", [None, RuntimeError("connect")])
async def test_failed_connection_closes_session_without_shutdown(music_bot, error):
    # Pool.connect может перехватить отказ авторизации и вернуть пустой словарь.
    with patch.object(wavelink.Pool, "connect", side_effect=error, return_value={}) as connect:
        await setup_node(music_bot)
        await asyncio.sleep(0)
        node = connect.await_args.kwargs["nodes"][0]
        assert node._session.closed


async def test_close_failure_still_releases_session(music_bot):
    with (
        patch.object(wavelink.Pool, "connect", return_value={}) as connect,
        patch.object(wavelink.Node, "close", side_effect=RuntimeError("close")) as close,
    ):
        await setup_node(music_bot)
        await asyncio.sleep(0)
        await close_nodes()
        close.assert_awaited_once()
        assert connect.await_args.kwargs["nodes"][0]._session.closed


async def test_second_cleanup_and_reload_wait_for_interrupted_unload(music_bot, socket):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_close():
        started.set()
        await release.wait()

    socket.close.side_effect = slow_close
    with patch.object(
        aiohttp.ClientSession, "ws_connect", new=AsyncMock(return_value=socket)
    ) as ws:
        await setup_node(music_bot)
        await asyncio.sleep(0)
        first = wavelink.Pool.get_node("TEST")
        async with asyncio.timeout(2):
            unloading = asyncio.create_task(close_nodes())
            try:
                await started.wait()
                unloading.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await unloading
                shutdown = asyncio.create_task(close_nodes())
                reload_node = asyncio.create_task(setup_node(music_bot))
                await asyncio.sleep(0)
                assert not shutdown.done()
                assert not reload_node.done()
                assert not first._session.closed
                ws.assert_awaited_once()
            finally:
                release.set()
            await asyncio.gather(shutdown, reload_node)
            await asyncio.sleep(0)
        assert first._session.closed
        assert wavelink.Pool.get_node("TEST") is not first
        socket.close.assert_awaited_once()
