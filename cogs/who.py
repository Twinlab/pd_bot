"""Публичный снимок игр, открытых сборов и общедоступных войсов."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import datetime
from typing import Any, cast

import discord
from discord import app_commands, ui
from discord.ext import commands

from utils.activity.helpers import is_application
from utils.error_handler import command_error_handler, safe_send_error
from utils.room import open_parties, plain_label, start_party
from utils.time_utils import MOSCOW_TZ

logger = logging.getLogger("bot.cogs.who")


def _public_voice(channel: discord.VoiceChannel, guild: discord.Guild) -> bool:
    # У нажавшего «Обновить» могут быть права администратора.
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


def _roster(title: str, names: list[str]) -> list[str]:
    """При переносе очень длинного состава повторяет название игры или войса."""
    lines = []
    prefix = f"{title} — "
    line = prefix
    for name in sorted(names, key=str.casefold):
        if len(line) + len(name) + 2 > 1600:
            lines.append(line)
            line = prefix
        line += (", " if line != prefix else "") + name
    return [*lines, line]


def _lines(guild: discord.Guild, parties: list[str]) -> list[str]:
    games: dict[str, list[str]] = defaultdict(list)
    for member in guild.members:
        if is_application(member) or member.status in (
            discord.Status.offline,
            discord.Status.invisible,
        ):
            continue
        for activity in member.activities:
            if activity.type == discord.ActivityType.playing and activity.name:
                games[activity.name].append(plain_label(member.display_name, 32))
                break

    lines = [f"📣 {party}" for party in parties]
    for game in sorted(games, key=lambda g: (-len(games[g]), g.casefold())):
        names = games[game]
        count = f" ({len(names)})" if len(names) > 1 else ""
        lines.extend(_roster(f"🎮 **{plain_label(game)}**{count}", names))

    for channel in guild.voice_channels:
        if not _public_voice(channel, guild):
            continue
        people = [plain_label(m.display_name, 32) for m in channel.members if not is_application(m)]
        if people:
            lines.extend(_roster(f"🔊 {channel.mention} ({len(people)})", people))
    return lines


def _pages(lines: list[str]) -> list[str]:
    pages: list[str] = []
    page = ""
    for line in lines:
        if len(page) + len(line) + 1 > 2600 and page:
            pages.append(page)
            page = ""
        page = f"{page}\n{line}" if page else line
    pages.append(page or "Пока тихо. Соберём пати?")
    return pages


class WhoButton(
    ui.DynamicItem[ui.Button], template=r"who:(?P<action>party|refresh|prev|next):(?P<page>\d+)"
):
    """Номер страницы хранится в кнопке, поэтому командой можно пользоваться после перезапуска."""

    def __init__(self, action: str, page: int, *, disabled: bool = False) -> None:
        self.action = action
        self.page = page
        labels = {"party": "Собрать пати", "refresh": "Обновить", "prev": "Назад", "next": "Дальше"}
        super().__init__(
            ui.Button(
                label=labels[action],
                custom_id=f"who:{action}:{page}",
                disabled=disabled,
                style=discord.ButtonStyle.primary
                if action == "party"
                else discord.ButtonStyle.secondary,
            )
        )

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: ui.Item[Any], match: re.Match[str]
    ) -> WhoButton:
        """Восстанавливает действие для уже опубликованной карточки."""
        return cls(match["action"], int(match["page"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        """Обновляет общее сообщение или открывает личную форму нажавшему."""
        if not isinstance(interaction.user, discord.Member):
            await safe_send_error(interaction, "Открой /who на сервере.")
            return
        try:
            if self.action == "party":
                await start_party(interaction)
                return
            delta = {"prev": -1, "next": 1, "refresh": 0}[self.action]
            view = WhoView(
                cast(commands.Bot, interaction.client), interaction.user, self.page + delta
            )
            await interaction.response.edit_message(
                view=view, allowed_mentions=discord.AllowedMentions.none()
            )
        except Exception:
            logger.exception("Не удалось выполнить действие /who")
            await safe_send_error(interaction, "Не получилось. Попробуй ещё раз.")


class WhoView(ui.LayoutView):
    """Общая карточка с обновлением в исходном сообщении."""

    def __init__(self, bot: commands.Bot, viewer: discord.Member, page: int = 0) -> None:
        super().__init__(timeout=None)
        parties = open_parties(bot, viewer, public=True)
        pages = _pages(_lines(viewer.guild, parties))
        self.page = max(0, min(page, len(pages) - 1))
        number = f" · {self.page + 1}/{len(pages)}" if len(pages) > 1 else ""
        box: ui.Container = ui.Container(accent_colour=discord.Colour.blurple())
        box.add_item(
            ui.TextDisplay(
                f"**PD Room · Кто играет?**　{datetime.now(MOSCOW_TZ):%H:%M} МСК{number}\n"
                + pages[self.page]
            )
        )
        controls: ui.ActionRow = ui.ActionRow()
        if len(pages) > 1:
            controls.add_item(WhoButton("prev", self.page, disabled=self.page == 0))
            controls.add_item(WhoButton("next", self.page, disabled=self.page == len(pages) - 1))
        controls.add_item(WhoButton("refresh", self.page))
        controls.add_item(WhoButton("party", self.page))
        box.add_item(controls)
        self.add_item(box)


class WhoCog(commands.Cog):
    """Публикует общую сводку в канале вызова."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        """Подключает кнопки предыдущих публикаций."""
        self.bot.add_dynamic_items(WhoButton)

    async def cog_unload(self) -> None:
        """Отключает обработчики при выгрузке."""
        self.bot.remove_dynamic_items(WhoButton)

    @app_commands.command(
        name="who", description="Кто играет и кто в войсе. Сводка видна всему каналу."
    )
    @app_commands.guild_only()
    @command_error_handler
    async def who(self, interaction: discord.Interaction) -> None:
        """Показывает общую сводку по серверу."""
        await self.open_view(interaction)

    async def open_view(self, interaction: discord.Interaction) -> None:
        """Публикует сводку из /help или /who."""
        if not isinstance(interaction.user, discord.Member):
            await safe_send_error(interaction, "Открой /who на сервере.")
            return
        await interaction.response.send_message(
            view=WhoView(self.bot, interaction.user),
            ephemeral=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot: commands.Bot) -> None:
    """Регистрирует /who."""
    await bot.add_cog(WhoCog(bot))
