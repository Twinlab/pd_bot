"""Персональная рассылка только по утверждённому списку и подтверждённому выпуску."""

import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.user_stats import UserStatsTracker
from utils.wrapped import replay
from utils.wrapped.delivery import DeliveryResult, WrappedDelivery

UID = 123456789012345678
PNG = b"\x89PNG\r\n\x1a\nexample"


@pytest.fixture
def package(tmp_path):
    for name in ("personal.png", "announce.png"):
        (tmp_path / name).write_bytes(PNG)
    manifest = {
        "year": 2026,
        "images": {
            name: hashlib.sha256(PNG).hexdigest() for name in ("personal.png", "announce.png")
        },
        "direct": {str(UID + i): f"личка {i}" for i in range(35)},
        "announcement": "всех с наступающим!",
    }
    payload = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    manifest["pages_id"] = "b" * 64
    manifest["release"] = hashlib.sha256(
        (manifest["pages_id"] + hashlib.sha256(payload).hexdigest()).encode()
    ).hexdigest()
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


async def test_exact_membership_and_buttons(package):
    bundle = replay._read(package)
    with pytest.raises(KeyError):
        bundle.prepare(UID + 35)
    for uid in (0, UID):
        message = bundle.prepare(uid)
        assert message.content is None
        assert isinstance(message.view, discord.ui.LayoutView)
        items = message.view.to_components()[0]["components"]
        kind = "personal" if uid else "yearly"
        assert (
            items[0]["items"][0]["media"]["url"] == f"attachment://pd-wrapped-{kind}-2026-{uid}.png"
        )
        assert items[1]["content"] == ("личка 0" if uid else "всех с наступающим!")
        assert [x["url"] for x in items[-1]["components"]] == (
            [replay.PERSONAL] if uid else [replay.SERVER, replay.PERSONAL]
        )
    (package / "personal.png").write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        replay._read(package)


async def test_release_gate(package):
    with (
        patch.object(replay, "ROOT", package),
        patch.object(replay, "datetime", wraps=datetime) as clock,
        patch.object(replay.aiohttp, "ClientSession") as session,
    ):
        clock.now.return_value = datetime(2026, 12, 30, 16, 59, 59, tzinfo=UTC)
        with pytest.raises(RuntimeError):
            await replay.released_replay()
        session.assert_not_called()
        clock.now.return_value = datetime(2026, 12, 30, 17, tzinfo=UTC)
        client = MagicMock()
        session.return_value.__aenter__.return_value = client
        response = client.get.return_value.__aenter__.return_value
        response.status = 200
        response.json = AsyncMock(return_value={"release": "old"})
        with pytest.raises(RuntimeError):
            await replay.released_replay()
        response.json.return_value = {"release": replay._read(package).release}
        assert len((await replay.released_replay()).direct) == 35


async def test_replay_does_not_send_to_silent_members_or_repeat(package):
    bundle = replay._read(package)
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    guild = MagicMock(unavailable=False)
    members = {}
    for i in range(36):
        member = MagicMock(spec=discord.Member)
        member.bot = False
        dm = MagicMock(spec=discord.DMChannel)
        dm.id = UID + i
        dm.send = AsyncMock(return_value=SimpleNamespace(id=UID + i))
        member.create_dm = AsyncMock(return_value=dm)
        members[UID + i] = member
    guild.get_member.side_effect = members.get
    tracker.bot = MagicMock(guilds=[guild])
    tracker.bot.user.id = 42
    tracker._disconnected_at = None
    tracker._guild_unavailable = False
    public = MagicMock(id=42)
    public.send = AsyncMock(return_value=SimpleNamespace(id=43))
    tracker._report_channel = MagicMock(return_value=public)
    config = SimpleNamespace(schedule=SimpleNamespace(replay_2026=True), dm_send_delay=0)
    with (
        patch("cogs.user_stats.released_replay", return_value=bundle),
        patch("cogs.user_stats.get_settings", return_value=SimpleNamespace(user_stats=config)),
    ):
        for result in (DeliveryResult.SENT, DeliveryResult.ALREADY_SENT):
            tracker.wrapped_delivery = WrappedDelivery(package / "journal.json")
            assert await tracker._post_server_wrapped("yearly", 2026, None) == result
            await tracker._broadcast_personal_wrapped(2026)
    public.send.assert_awaited_once()
    members[UID + 35].create_dm.assert_not_awaited()
    for i in range(35):
        send = members[UID + i].create_dm.return_value.send
        send.assert_awaited_once()
        kwargs = send.await_args.kwargs
        assert kwargs["allowed_mentions"].everyone is False
        assert kwargs["view"].to_components()[0]["components"][1]["content"] == f"личка {i}"
