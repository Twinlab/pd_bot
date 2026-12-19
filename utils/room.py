"""Доступ к действиям главного меню и подборке участников сервера."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

import discord
from discord.ext import commands

from utils.channel_permissions import public_message_channel_ids
from utils.error_handler import safe_send_error
from utils.time_utils import MOSCOW_TZ

if TYPE_CHECKING:
    from cogs.party import PartyCog


def public_voice(channel: discord.VoiceChannel, guild: discord.Guild) -> bool:
    """Проверяет доступность войса для публичной карточки независимо от прав автора."""
    access = channel.permissions_for(guild.default_role)
    return (
        channel != guild.afk_channel
        and access.view_channel
        and access.connect
        and not any(
            rule.view_channel is False or rule.connect is False
            for rule in channel.overwrites.values()
        )
    )


def plain_label(text: str, limit: int = 48) -> str:
    """Нейтрализует разметку, ссылки и упоминания в короткой подписи."""
    text = " ".join(text.split()).translate(str.maketrans("@<>:", "＠＜＞꞉"))
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return discord.utils.escape_markdown(text, ignore_links=False)


def panel_url(member: discord.Member, channel_id: int, message_id: int) -> str | None:
    """Возвращает ссылку только для читаемого канала с доступной историей."""
    channel = member.guild.get_channel(channel_id)
    if channel is None:
        return None
    access = channel.permissions_for(member)
    if not access.view_channel or not access.read_message_history:
        return None
    return f"https://discord.com/channels/{member.guild.id}/{channel_id}/{message_id}"


def open_parties(bot: commands.Bot, member: discord.Member, *, public: bool = False) -> list[str]:
    """Собирает ссылки на доступные незавершённые сборы, начиная с ближайшего."""
    cog = cast("PartyCog | None", bot.get_cog("PartyCog"))
    if cog is None:
        return []
    now = datetime.now(UTC)
    allowed = public_message_channel_ids(member.guild) if public else None
    links = []
    for party in sorted(cog.manager.all_active(), key=lambda p: p.deadline):
        if party.finalized or party.guild_id != member.guild.id or party.deadline <= now:
            continue
        try:
            cog.ensure_available(party.id)
        except RuntimeError:
            continue
        if allowed is not None and party.channel_id not in allowed:
            continue
        url = panel_url(member, party.channel_id, party.public_message_id)
        if url is None:
            continue
        role = member.guild.get_role(party.role_id)
        name = plain_label(role.name, 32) if role else "Сбор"
        start = party.deadline.astimezone(MOSCOW_TZ)
        links.append(
            f"[{name}]({url}) · {len(party.ready)}/{party.count} · {start:%d.%m %H:%M} МСК"
        )
    return links


async def start_party(interaction: discord.Interaction) -> None:
    """Открывает общую форму с теми же проверками, что и команда /party."""
    cog = cast("PartyCog | None", cast(commands.Bot, interaction.client).get_cog("PartyCog"))
    if cog is None:
        await safe_send_error(interaction, "Сборы пока недоступны. Попробуй позже.")
        return
    await cog.open_setup(interaction)
