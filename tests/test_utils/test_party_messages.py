"""Публикация, обновление и восстановление карточек сбора без сети."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.party import PartyCog
from config.settings import PartyConfig
from utils.party.manager import Party
from utils.party.messages import PartyMessages, build_final_notice, build_placeholder
from utils.ui.testing import joined_text, text_blocks


@pytest.fixture
def party() -> Party:
    start = datetime(2026, 12, 31, 12, tzinfo=UTC)
    return Party(
        id="g",
        guild_id=1,
        channel_id=2,
        public_message_id=3,
        role_id=4,
        initiator_id=5,
        count=2,
        comment="идём",
        created_at=start,
        deadline=start + timedelta(minutes=10),
        joined_order=[5, 6, 7],
    )


@pytest.fixture
def messages(mock_bot) -> PartyMessages:
    mock_bot.get_guild.return_value = None
    mock_bot.get_user.return_value = None
    return PartyCog(mock_bot).messages


def test_placeholder() -> None:
    view = build_placeholder("Рейд")
    assert view.timeout is None
    assert text_blocks(view) == ["## Сбор пати: Рейд", "Готовлю сбор…"]


@pytest.mark.parametrize(
    ("check", "confirmed", "notice"),
    [
        (False, [], "полный <@5> <@6>"),
        (True, [], "пустой "),
        (True, [6], "частичный <@6>"),
        (True, [6, 5], "полный <@6> <@5>"),
    ],
)
def test_final_notice_uses_only_the_relevant_roster(party, check, confirmed, notice):
    config = PartyConfig(
        finished_message_template="полный {ready_pings}",
        partial_finished_message="частичный {ready_pings}",
        empty_finished_message="пустой {ready_pings}",
    )
    party.ready_check_started = check
    party.confirmed = confirmed
    assert build_final_notice(party, "Матч", config) == notice


async def test_temporary_dm_error_keeps_saved_invitation_for_retry(messages, party, mock_bot):
    party.dm_message_ids = {5: (15, 25), 6: (16, 26), 7: (17, 27)}
    channels = {uid: MagicMock(spec=discord.DMChannel, id=uid + 10) for uid in (5, 6, 7)}
    mock_bot.fetch_user.side_effect = lambda uid: MagicMock(
        create_dm=AsyncMock(return_value=channels[uid])
    )
    channels[6].fetch_message.side_effect = discord.NotFound(MagicMock(status=404), "gone")
    channels[7].fetch_message.side_effect = discord.HTTPException(MagicMock(status=503), "busy")
    restored, missing = await messages.restore_invitations(party)
    assert restored == {5: channels[5].fetch_message.return_value}
    assert missing == [6]
    assert set(party.dm_message_ids) == {5, 6, 7}


async def test_mismatched_dm_channel_is_never_read(messages, party, mock_bot):
    party.dm_message_ids = {5: (15, 25)}
    other = MagicMock(spec=discord.DMChannel, id=99)
    mock_bot.get_user.return_value = MagicMock(create_dm=AsyncMock(return_value=other))
    with pytest.raises(ValueError, match="не принадлежит"):
        await messages.restore_invitations(party)
    other.fetch_message.assert_not_called()


async def test_public_refresh_replaces_stale_card_after_closure(messages, party, mock_bot):
    channel = MagicMock(spec=discord.TextChannel)
    message = MagicMock(spec=discord.Message)
    channel.fetch_message.return_value = message
    mock_bot.fetch_channel.return_value = channel

    async def close_during_edit(*, view):
        party.finalized = True

    message.edit.side_effect = close_during_edit
    assert await messages.refresh_public(party)
    mock_bot.fetch_channel.assert_awaited_once_with(party.channel_id)
    channel.fetch_message.assert_awaited_once_with(party.public_message_id)
    first, last = message.edit.await_args_list
    assert "Сбор пати" in joined_text(first.kwargs["view"])
    assert "Сбор закрыт" in joined_text(last.kwargs["view"])


async def test_confirmation_buttons_update_before_public_card(messages, party):
    order = []
    messages.refresh_dms = AsyncMock(side_effect=lambda p: order.append("dm"))
    messages.refresh_public = AsyncMock(side_effect=lambda p: order.append("channel"))
    await messages.refresh_check(party)
    assert order == ["dm", "channel"]
