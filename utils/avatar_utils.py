"""Серверный и глобальный аватары участника Discord."""

import logging

import discord
from discord.ext import commands

logger = logging.getLogger("bot.utils.avatar_utils")


async def display_avatar(
    ctx: commands.Context, mentioned_user: discord.abc.User | None = None
) -> None:
    """Показывает аватар участника и ссылки на серверное и глобальное изображения."""
    if not mentioned_user:
        mentioned_user = ctx.author
    # type: ignore

    # Если серверного аватара нет, display_avatar уже содержит глобальный.
    server_avatar = mentioned_user.display_avatar.with_size(1024).url
    global_avatar = (
        mentioned_user.avatar.with_size(1024).url
        if mentioned_user.avatar
        else mentioned_user.default_avatar.with_size(1024).url
    )

    embed = discord.Embed(title=f"Аватар {mentioned_user.display_name}", color=discord.Color.blue())
    embed.set_image(url=server_avatar)
    embed.description = (
        f"[Серверный аватар]({server_avatar}) | [Глобальный аватар]({global_avatar})"
    )

    await ctx.send(embed=embed)
