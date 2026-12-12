"""Карточки рейтингов реакций и кнопки переключения страниц."""

from collections.abc import Sequence
from typing import Literal

import discord
from discord import ButtonStyle, Interaction, ui

from config import get_settings
from utils.time_utils import MONTH_NAMES_RU
from utils.top_reactions_data_manager import AuthorLeaderboardEntry, LeaderboardEntry, PeriodType

type LeaderboardKind = Literal["messages", "authors"]
type Entry = LeaderboardEntry | AuthorLeaderboardEntry

_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}

# Экранируем разметку ссылок и кода, сохраняя эмодзи и упоминания Discord.
_PREVIEW_TRANSLATE = str.maketrans(
    {
        "\\": r"\\",
        "[": r"\[",
        "]": r"\]",
        "`": r"\`",
    }
)


def _period_label(period: PeriodType, *, year: int | None = None, month: int | None = None) -> str:
    if month is not None:
        name = MONTH_NAMES_RU.get(month, str(month)).lower()
        return f"{name} {year}" if year is not None else name
    if year is not None:
        return str(year)
    if period == "month":
        return "месяц"
    if period == "year":
        return "год"
    return "всё время"


def _format_preview(content: str, max_len: int) -> str:
    text = " ".join(content.split())
    if not text:
        return "*(вложение / без текста)*"
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text.translate(_PREVIEW_TRANSLATE)


def _format_entry(entry: Entry, rank: int, guild: discord.Guild | None, preview_len: int) -> str:
    prefix = _MEDALS.get(rank, f"`#{rank}`")
    member = guild.get_member(entry.author_id) if guild else None
    author = member.mention if member is not None else f"<@{entry.author_id}>"
    if isinstance(entry, AuthorLeaderboardEntry):
        return (
            f"{prefix} {author} — **{entry.total_reactions}** реакций "
            f"за {entry.message_count} сообщ."
        )

    preview = _format_preview(entry.content, preview_len)
    marker = " *(архив)*" if entry.is_historical else ""
    return (
        f"{prefix} **{entry.reactor_count}** реакций{marker} • {author}\n"
        f"> {preview}  •  [перейти ↗]({entry.jump_url})"
    )


def _build_container(
    *,
    entries: Sequence[Entry],
    page: int,
    total_pages: int,
    period: PeriodType,
    guild: discord.Guild | None,
    year: int | None = None,
    month: int | None = None,
    empty_kind: LeaderboardKind = "messages",
) -> ui.Container:
    settings = get_settings()
    cfg = settings.top_reactions
    authors = isinstance(entries[0], AuthorLeaderboardEntry) if entries else empty_kind == "authors"
    title = "👑 Топ авторов" if authors else "🏆 Топ сообщений"
    label = _period_label(period, year=year, month=month)
    container: ui.Container = ui.Container(accent_colour=settings.get_discord_color("default"))
    container.add_item(ui.TextDisplay(f"## {title} · {label}"))

    if not entries:
        subject = "авторов" if authors else "сообщений"
        container.add_item(ui.TextDisplay(f"*Пока нет {subject} с реакциями за этот период.*"))
        return container

    separator = "\n" if authors else "\n\n"
    body = separator.join(
        _format_entry(entry, rank, guild, cfg.preview_inline_length)
        for rank, entry in enumerate(entries, start=page * cfg.per_page + 1)
    )
    container.add_item(ui.TextDisplay(body))
    if total_pages > 1:
        container.add_item(ui.TextDisplay(f"-# Страница {page + 1} из {total_pages}"))
    return container


def monthly_report_view(
    entries: Sequence[LeaderboardEntry],
    *,
    guild: discord.Guild,
    per_page: int,
    year: int,
    month: int,
) -> ui.LayoutView:
    """Собирает первую страницу месячного отчёта без кнопок."""
    view: ui.LayoutView = ui.LayoutView(timeout=None)
    label = _period_label("month", year=year, month=month)
    view.add_item(ui.TextDisplay(f"📊 Ежемесячный отчёт по реакциям за **{label}**"))
    view.add_item(
        _build_container(
            entries=entries[:per_page],
            page=0,
            total_pages=max(1, (len(entries) + per_page - 1) // per_page),
            period="month",
            guild=guild,
            year=year,
            month=month,
        )
    )
    return view


class _LeaderboardPager(ui.ActionRow["TopReactionsView"]):
    """Ряд кнопок пагинации внутри :class:`TopReactionsView` (Components V2)."""

    @ui.button(label="⬅️ Назад", style=ButtonStyle.gray, custom_id="top_reactions_prev")
    async def prev_button(self, interaction: Interaction, button: ui.Button) -> None:
        await self.view.change_page(interaction, -1)

    @ui.button(label="Вперёд ➡️", style=ButtonStyle.gray, custom_id="top_reactions_next")
    async def next_button(self, interaction: Interaction, button: ui.Button) -> None:
        await self.view.change_page(interaction, 1)


class TopReactionsView(ui.LayoutView):
    """Рейтинг сообщений или авторов, который может листать инициатор команды."""

    def __init__(
        self,
        *,
        entries: Sequence[Entry],
        period: PeriodType,
        per_page: int,
        guild: discord.Guild | None,
        invoker_id: int,
        timeout: int,
        year: int | None = None,
        month: int | None = None,
    ) -> None:
        super().__init__(timeout=timeout)
        self.entries = entries
        self.period = period
        self.per_page = per_page
        self.guild = guild
        self.invoker_id = invoker_id
        self.year = year
        self.month = month
        self.current_page = 0
        self.total_pages = max(1, (len(entries) + per_page - 1) // per_page)
        self.message: discord.Message | None = None
        self._pager = _LeaderboardPager()
        self._render()

    def _page_entries(self) -> Sequence[Entry]:
        start = self.current_page * self.per_page
        return self.entries[start : start + self.per_page]

    def _render(self) -> None:
        self.clear_items()
        container = _build_container(
            entries=self._page_entries(),
            page=self.current_page,
            total_pages=self.total_pages,
            period=self.period,
            guild=self.guild,
            year=self.year,
            month=self.month,
        )
        if self.total_pages > 1:
            container.add_item(self._pager)
            self._pager.prev_button.disabled = self.current_page == 0
            self._pager.next_button.disabled = self.current_page == self.total_pages - 1
        self.add_item(container)

    async def interaction_check(self, interaction: Interaction) -> bool:
        """Только инициатор может листать страницы."""
        if interaction.user.id != self.invoker_id:
            await interaction.response.send_message(
                "Только тот, кто вызвал команду, может листать страницы.", ephemeral=True
            )
            return False
        return True

    async def change_page(self, interaction: Interaction, delta: int) -> None:
        """Сдвигает страницу на ``delta`` и перерисовывает сообщение."""
        new_page = self.current_page + delta
        if 0 <= new_page < self.total_pages:
            self.current_page = new_page
            self._render()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        else:
            await interaction.response.defer()

    async def on_timeout(self) -> None:
        """Отключает обе кнопки по истечении времени просмотра."""
        self._pager.prev_button.disabled = True
        self._pager.next_button.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass


def leaderboard_view(
    entries: Sequence[Entry],
    *,
    kind: LeaderboardKind,
    period: PeriodType,
    guild: discord.Guild | None,
    invoker_id: int,
    year: int | None = None,
    month: int | None = None,
) -> ui.LayoutView:
    """Возвращает статичную карточку для пустого рейтинга или листаемую для результатов."""
    if not entries:
        empty: ui.LayoutView = ui.LayoutView(timeout=None)
        empty.add_item(
            _build_container(
                entries=entries,
                page=0,
                total_pages=1,
                period=period,
                guild=guild,
                year=year,
                month=month,
                empty_kind=kind,
            )
        )
        return empty

    cfg = get_settings().top_reactions
    return TopReactionsView(
        entries=entries,
        period=period,
        per_page=cfg.per_page,
        guild=guild,
        invoker_id=invoker_id,
        timeout=cfg.view_timeout,
        year=year,
        month=month,
    )
