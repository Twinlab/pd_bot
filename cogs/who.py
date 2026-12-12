"""Личный обзор игроков, доступных голосовых каналов и добровольных статусов."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import discord
from discord import app_commands, ui
from discord.ext import commands

from utils.activity.helpers import is_application
from utils.error_handler import command_error_handler, handle_app_command_error, safe_send_error
from utils.room import open_parties, plain_label, start_party
from utils.time_utils import MOSCOW_TZ


@dataclass(frozen=True, slots=True)
class Availability:
    """До какого момента участник готов играть и во что."""

    until: datetime
    game: str


def _deadline(value: str, now: datetime) -> datetime:
    parts = value.strip().split(":")
    if (
        len(parts) != 2
        or len(parts[0]) not in (1, 2)
        or len(parts[1]) != 2
        or not all(part.isascii() and part.isdigit() for part in parts)
    ):
        raise ValueError
    target = now.replace(hour=int(parts[0]), minute=int(parts[1]), second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    if target - now > timedelta(hours=12):
        raise ValueError
    return target


def _pages(viewer: discord.Member, free: dict[int, Availability], parties: list[str]) -> list[str]:
    guild = viewer.guild
    groups: dict[str, list[str]] = defaultdict(list)
    available = []
    for member in guild.members:
        if is_application(member):
            continue
        name = plain_label(member.display_name, 32)
        if status := free.get(member.id):
            game = f" · {plain_label(status.game)}" if status.game else ""
            available.append(f"{name}{game} · до <t:{int(status.until.timestamp())}:t>")
        if member.status in (discord.Status.offline, discord.Status.invisible):
            continue
        game_name = next(
            (
                a.name
                for a in member.activities
                if a.type == discord.ActivityType.playing and a.name
            ),
            None,
        )
        if game_name:
            groups[game_name].append(name)

    sections: list[tuple[str, list[str], str]] = []
    if available:
        sections.append(("🟢 Свободны", sorted(available, key=str.casefold), "\n"))
    if parties:
        sections.append(("📣 Открытые сборы", parties, "\n"))
    for game in sorted(groups, key=lambda g: (-len(groups[g]), g.casefold())):
        sections.append(
            (
                f"🎮 {plain_label(game)} · {len(groups[game])}",
                sorted(groups[game], key=str.casefold),
                " · ",
            )
        )
    for channel in guild.voice_channels:
        if channel == guild.afk_channel:
            continue
        access = channel.permissions_for(viewer)
        if not (access.view_channel and access.connect):
            continue
        names = sorted(
            (plain_label(m.display_name, 32) for m in channel.members if not is_application(m)),
            key=str.casefold,
        )
        if names:
            sections.append((f"🔊 {channel.mention} · {len(names)}", names, " · "))

    # Повторяем заголовок после разрыва страницы, не режем ссылки и имена.
    pages: list[str] = []
    page = ""
    for title, items, separator in sections:
        header = f"### {title}\n"
        block = header
        for item in items:
            if len(page) + len(block) + len(item) + len(separator) > 2600:
                pages.append((page + block).rstrip() if block != header else page.rstrip())
                page, block = "", header
            block += (separator if block != header else "") + item
        page += block + "\n\n"
    pages.append(page.rstrip() or "Пока тихо. Отметься, если хочешь сыграть, или создай сбор.")
    return pages


class WhoCog(commands.Cog):
    """Хранит только временные отметки участников единственного сервера."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.free: dict[int, Availability] = {}
        self._timers: dict[int, asyncio.TimerHandle] = {}

    def set_free(self, uid: int, status: Availability | None) -> None:
        """Заменяет или снимает статус вместе с таймером истечения."""
        if timer := self._timers.pop(uid, None):
            timer.cancel()
        self.free.pop(uid, None)
        if status is not None:
            delay = (status.until - datetime.now(MOSCOW_TZ)).total_seconds()
            if delay > 0:
                self.free[uid] = status
                self._timers[uid] = asyncio.get_running_loop().call_later(
                    delay, self.set_free, uid, None
                )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """Удаляет отметку при выходе с сервера."""
        self.set_free(member.id, None)

    async def cog_unload(self) -> None:
        """Отменяет оставшиеся таймеры."""
        for uid in tuple(self.free):
            self.set_free(uid, None)

    @app_commands.command(name="who", description="Кто играет, кто в войсе и кого можно позвать.")
    @app_commands.guild_only()
    @command_error_handler
    async def who(self, interaction: discord.Interaction) -> None:
        """Показывает личную сводку по серверу."""
        await self.open_view(interaction)

    async def open_view(self, interaction: discord.Interaction) -> None:
        """Открывает сводку из /help или /who."""
        if not isinstance(interaction.user, discord.Member):
            await safe_send_error(interaction, "Открой /who на сервере.")
            return
        view = WhoView(self, interaction.user.id)
        view.render(interaction.user)
        await interaction.response.send_message(
            view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )
        view.message = await interaction.original_response()


class FreeModal(ui.Modal, title="Я свободен"):
    """Установка статуса без публикации сообщения."""

    def __init__(self, panel: WhoView) -> None:
        super().__init__(timeout=180)
        self.panel = panel
        self.until: ui.TextInput[FreeModal] = ui.TextInput(placeholder="23:30", max_length=5)
        self.game: ui.TextInput[FreeModal] = ui.TextInput(
            required=False, max_length=40, placeholder="Например, CS2"
        )
        self.add_item(
            ui.Label(
                text="Свободен до · МСК",
                description="ЧЧ:ММ в ближайшие 12 часов. Статус виден всем участникам сервера.",
                component=self.until,
            )
        )
        self.add_item(ui.Label(text="Во что хочешь сыграть?", component=self.game))
        if current := panel.cog.free.get(panel.owner):
            self.until.default = current.until.strftime("%H:%M")
            self.game.default = current.game

    async def on_submit(self, interaction: discord.Interaction) -> None:
        """Проверяет время в момент подтверждения, включая переход через полночь."""
        if interaction.user.id != self.panel.owner:
            await safe_send_error(interaction, "Открой своё меню через /who.")
            return
        try:
            until = _deadline(self.until.value, datetime.now(MOSCOW_TZ))
        except ValueError:
            await safe_send_error(
                interaction, "Введи время по Москве в ближайшие 12 часов, например 23:30."
            )
            return
        await self.panel.update(interaction, status=Availability(until, self.game.value.strip()))

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        """Сообщает об ошибке только автору."""
        await handle_app_command_error(
            interaction,
            app_commands.AppCommandError(str(error)).with_traceback(error.__traceback__),
        )


class WhoView(ui.LayoutView):
    """Снимок, который можно обновить или перелистать с повторной проверкой прав."""

    def __init__(self, cog: WhoCog, owner: int) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.owner = owner
        self.page = 0
        self.message: discord.InteractionMessage | None = None
        self.lock = asyncio.Lock()

    def render(self, viewer: discord.Member) -> None:
        """Строит страницу из свежего кэша сервера."""
        now = datetime.now(MOSCOW_TZ)
        for uid, value in list(self.cog.free.items()):
            if value.until <= now:
                self.cog.set_free(uid, None)
        pages = _pages(viewer, self.cog.free, open_parties(self.cog.bot, viewer))
        self.page = max(0, min(self.page, len(pages) - 1))
        self.clear_items()
        box: ui.Container = ui.Container(accent_colour=discord.Colour.blurple())
        box.add_item(ui.TextDisplay("## PD Room · Кто играет?"))
        box.add_item(ui.TextDisplay(pages[self.page]))
        box.add_item(ui.Separator())
        active = self.cog.free.get(self.owner)
        hint = (
            f"Твой статус до {active.until:%d.%m %H:%M} МСК"
            if active
            else "Статус «Я свободен» виден всем на сервере, даже если ты невидим."
        )
        box.add_item(
            ui.TextDisplay(
                f"-# {hint}\n-# Снимок на {now:%H:%M} МСК · {self.page + 1}/{len(pages)} · Канал открывается по названию."
            )
        )
        if len(pages) > 1:
            box.add_item(
                ui.ActionRow(
                    _Action("Назад", -1, disabled=self.page == 0),
                    _Action("Дальше", 1, disabled=self.page == len(pages) - 1),
                )
            )
        controls = ui.ActionRow(
            _Action(
                "Изменить" if active else "Я свободен", "free", style=discord.ButtonStyle.success
            )
        )
        if active:
            controls.add_item(_Action("Снять статус", "clear"))
        controls.add_item(_Action("Обновить", "refresh"))
        controls.add_item(_Action("Собрать пати", "party", style=discord.ButtonStyle.primary))
        box.add_item(controls)
        self.add_item(box)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Запрещает управление чужим или устаревшим сообщением."""
        if (
            interaction.user.id != self.owner
            or not isinstance(interaction.user, discord.Member)
            or self.is_finished()
            or self.cog.bot.get_cog("WhoCog") is not self.cog
        ):
            await safe_send_error(interaction, "Открой своё меню через /who.")
            return False
        return True

    async def update(
        self,
        interaction: discord.Interaction,
        *,
        delta: int = 0,
        clear: bool = False,
        status: Availability | None = None,
    ) -> None:
        """Применяет выбор участника и обновляет исходное сообщение."""
        async with self.lock:
            if not await self.interaction_check(interaction) or not isinstance(
                interaction.user, discord.Member
            ):
                return
            if clear or status:
                self.cog.set_free(self.owner, status)
                self.page = 0
            self.page += delta
            self.render(interaction.user)
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

    async def on_timeout(self) -> None:
        """Убирает устаревшие статусы с закрытой панели."""
        async with self.lock:
            self.clear_items()
            self.add_item(ui.TextDisplay("Снимок устарел. Открой /who заново."))
            if self.message:
                try:
                    await self.message.edit(view=self)
                except discord.HTTPException:
                    pass

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: ui.Item[Any]
    ) -> None:
        """Отвечает на ошибку компонента приватно."""
        await handle_app_command_error(
            interaction,
            app_commands.AppCommandError(str(error)).with_traceback(error.__traceback__),
        )


class _Action(ui.Button[WhoView]):
    def __init__(
        self,
        label: str,
        action: str | int,
        *,
        disabled: bool = False,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    ) -> None:
        super().__init__(label=label, style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.action == "party":
            await start_party(interaction)
        elif self.action == "free":
            await interaction.response.send_modal(FreeModal(self.view))
        else:
            await self.view.update(
                interaction,
                delta=self.action if isinstance(self.action, int) else 0,
                clear=self.action == "clear",
            )


async def setup(bot: commands.Bot) -> None:
    """Регистрирует /who."""
    await bot.add_cog(WhoCog(bot))
