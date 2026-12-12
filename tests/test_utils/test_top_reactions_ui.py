"""Карточки рейтингов, переключение страниц и формат превью реакций."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from config import get_settings
from utils.top_reactions_data_manager import AuthorLeaderboardEntry, LeaderboardEntry
from utils.ui.testing import joined_text
from utils.ui.top_reactions import (
    TopReactionsView,
    _build_container,
    _format_preview,
    _period_label,
    leaderboard_view,
    monthly_report_view,
)


class TestMessageRatings:
    """Места, подписи и ссылки сообщений."""

    def test_empty_entries(self):
        container = _build_container(
            entries=[],
            page=0,
            total_pages=1,
            period="month",
            guild=None,
        )
        assert "Пока нет" in joined_text(container)

    def test_with_entries(self):
        entries = [
            LeaderboardEntry(
                message_id=1,
                channel_id=2,
                author_id=3,
                content="Hello world",
                jump_url="https://discord.com/x/1",
                posted_at=datetime(2024, 1, 1, tzinfo=UTC),
                reactor_count=15,
                is_historical=False,
            ),
            LeaderboardEntry(
                message_id=2,
                channel_id=2,
                author_id=4,
                content="Архивное",
                jump_url="https://discord.com/x/2",
                posted_at=datetime(2020, 1, 1, tzinfo=UTC),
                reactor_count=42,
                is_historical=True,
            ),
        ]
        text = joined_text(
            _build_container(
                entries=entries,
                page=0,
                total_pages=1,
                period="all",
                guild=None,
            )
        )
        assert "🥇" in text
        assert "🥈" in text
        assert "15" in text
        assert "42" in text
        assert "архив" in text  # историческое помечено

    def test_pagination_footer(self):
        entries = [
            LeaderboardEntry(
                message_id=1,
                channel_id=2,
                author_id=3,
                content="x",
                jump_url="https://x",
                posted_at=datetime(2024, 1, 1, tzinfo=UTC),
                reactor_count=1,
                is_historical=False,
            )
        ]
        text = joined_text(
            _build_container(entries=entries, page=2, total_pages=5, period="all", guild=None)
        )
        assert "Страница 3 из 5" in text

    def test_rank_prefix_has_no_padding_spaces(self):
        """Регрессия: раньше использовался `:>2` → выводилось `#  4` вместо `#4`."""
        entries = [
            LeaderboardEntry(
                message_id=i,
                channel_id=2,
                author_id=3,
                content="x",
                jump_url=f"https://x/{i}",
                posted_at=datetime(2024, 1, 1, tzinfo=UTC),
                reactor_count=10 - i,
                is_historical=False,
            )
            for i in range(1, 6)
        ]
        text = joined_text(
            _build_container(entries=entries, page=0, total_pages=1, period="all", guild=None)
        )
        # Никаких ` #4` или ` # 4` — ранг должен быть слитный.
        assert "`#4`" in text
        assert "`#5`" in text
        assert "` #" not in text
        assert "`# " not in text

    def test_markdown_links_escaped_but_jump_link_intact(self):
        """Квадратные скобки из текста эскейпятся, а наш jump-link остаётся валидным."""
        nasty = (
            "[Нужна роль? Нажми на реакцию] (link): "
            "разрываем *ладдер* и `ворота` _соперников_ | очень длинное "
            "сообщение которое раньше ломало вёрстку"
        )
        entries = [
            LeaderboardEntry(
                message_id=1,
                channel_id=2,
                author_id=3,
                content=nasty,
                jump_url="https://discord.com/x/1",
                posted_at=datetime(2024, 1, 1, tzinfo=UTC),
                reactor_count=31,
                is_historical=False,
            )
        ]
        text = joined_text(
            _build_container(entries=entries, page=0, total_pages=1, period="all", guild=None)
        )
        assert r"\[" in text
        assert r"\]" in text
        assert "](https://discord.com/x/1)" in text

    def test_mentions_and_custom_emoji_survive(self):
        """Упоминания и кастомные эмодзи не эскейпятся — Discord их отрендерит."""
        content = "пинг <@&1366870323965726900> и эмодзи <:pepe:123456789>"
        entries = [
            LeaderboardEntry(
                message_id=1,
                channel_id=2,
                author_id=3,
                content=content,
                jump_url="https://discord.com/x/1",
                posted_at=datetime(2024, 1, 1, tzinfo=UTC),
                reactor_count=5,
                is_historical=False,
            )
        ]
        text = joined_text(
            _build_container(entries=entries, page=0, total_pages=1, period="all", guild=None)
        )
        assert "<@&1366870323965726900>" in text
        assert "<:pepe:123456789>" in text


class TestFormatPreview:
    """Юнит-тесты для _format_preview."""

    def test_collapses_whitespace(self):
        assert _format_preview("a   b\n\nc\td", 100) == "a b c d"

    def test_empty_returns_placeholder(self):
        assert _format_preview("", 100) == "*(вложение / без текста)*"
        assert _format_preview("   \n\t  ", 100) == "*(вложение / без текста)*"

    def test_truncates_to_max_len_with_ellipsis(self):
        result = _format_preview("a" * 200, max_len=50)
        assert len(result) == 50
        assert result.endswith("…")

    def test_escapes_brackets_but_not_parens(self):
        """Квадратные скобки блокируем (masked-link), круглые оставляем."""
        result = _format_preview("[click](url)", 100)
        assert result == r"\[click\](url)"

    def test_preserves_mentions_emoji_and_formatting(self):
        """Эскейпим только `[ ] \\``; упоминания/эмодзи/`*_~|>` остаются как есть."""
        result = _format_preview("a*b_c~d`e|f>g\\h <@&1> <:pepe:2>", 100)
        assert result == r"a*b_c~d\`e|f>g\\h <@&1> <:pepe:2>"

    def test_short_text_passes_through(self):
        assert _format_preview("hello world", 100) == "hello world"


class TestPaginationView:
    """Тесты пагинации."""

    def _make_entries(self, n: int) -> list[LeaderboardEntry]:
        return [
            LeaderboardEntry(
                message_id=i,
                channel_id=1,
                author_id=1,
                content=f"msg {i}",
                jump_url=f"https://x/{i}",
                posted_at=datetime(2024, 1, 1, tzinfo=UTC),
                reactor_count=n - i,
                is_historical=False,
            )
            for i in range(n)
        ]

    async def test_page_updates_and_timeout_disable_mentions(self):
        view = TopReactionsView(
            entries=self._make_entries(2),
            period="all",
            per_page=1,
            guild=None,
            invoker_id=1,
            timeout=60,
        )
        interaction = MagicMock(spec=discord.Interaction)
        interaction.response.edit_message = AsyncMock()
        view.message = MagicMock(spec=discord.Message)
        view.message.edit = AsyncMock()

        await view.change_page(interaction, 1)
        await view.on_timeout()

        for call in (
            interaction.response.edit_message.await_args,
            view.message.edit.await_args,
        ):
            assert (
                call.kwargs["allowed_mentions"].to_dict()
                == discord.AllowedMentions.none().to_dict()
            )

    @pytest.mark.asyncio
    async def test_total_pages_calculation(self):
        entries = self._make_entries(50)
        view = TopReactionsView(
            entries=entries,
            period="all",
            per_page=10,
            guild=None,
            invoker_id=1,
            timeout=60,
        )
        assert view.total_pages == 5

    @pytest.mark.asyncio
    async def test_page_entries_first_page(self):
        entries = self._make_entries(25)
        view = TopReactionsView(
            entries=entries,
            period="all",
            per_page=10,
            guild=None,
            invoker_id=1,
            timeout=60,
        )
        page = view._page_entries()
        assert len(page) == 10
        assert page[0].message_id == 0

    @pytest.mark.asyncio
    async def test_page_entries_last_page(self):
        entries = self._make_entries(25)
        view = TopReactionsView(
            entries=entries,
            period="all",
            per_page=10,
            guild=None,
            invoker_id=1,
            timeout=60,
        )
        view.current_page = 2
        page = view._page_entries()
        assert len(page) == 5  # остаток

    @pytest.mark.asyncio
    async def test_interaction_check_blocks_other_users(self):
        entries = self._make_entries(5)
        view = TopReactionsView(
            entries=entries,
            period="all",
            per_page=10,
            guild=None,
            invoker_id=42,
            timeout=60,
        )
        interaction = MagicMock()
        interaction.user.id = 999
        interaction.response.send_message = AsyncMock()
        result = await view.interaction_check(interaction)
        assert result is False
        interaction.response.send_message.assert_called_once()

    @pytest.mark.asyncio
    async def test_interaction_check_allows_invoker(self):
        entries = self._make_entries(5)
        view = TopReactionsView(
            entries=entries,
            period="all",
            per_page=10,
            guild=None,
            invoker_id=42,
            timeout=60,
        )
        interaction = MagicMock()
        interaction.user.id = 42
        result = await view.interaction_check(interaction)
        assert result is True


class TestPeriodLabel:
    """Подписи периода обеих таблиц."""

    def test_explicit_year_and_month(self):
        assert _period_label("month", year=2024, month=3) == "март 2024"

    def test_explicit_year_only(self):
        assert _period_label("month", year=2024) == "2024"

    def test_explicit_month_only(self):
        assert _period_label("month", month=11) == "ноябрь"

    def test_period_month_no_args(self):
        assert _period_label("month") == "месяц"

    def test_period_year_no_args(self):
        assert _period_label("year") == "год"

    def test_period_all_no_args(self):
        assert _period_label("all") == "всё время"


class TestAuthorRatings:
    """Суммарные реакции и число сообщений каждого автора."""

    def _make_authors(self, n: int) -> list[AuthorLeaderboardEntry]:
        return [
            AuthorLeaderboardEntry(
                author_id=100 + i,
                total_reactions=(n - i) * 5,
                message_count=n - i,
            )
            for i in range(n)
        ]

    def test_empty_entries_show_placeholder(self):
        text = joined_text(
            _build_container(
                empty_kind="authors",
                entries=[],
                page=0,
                total_pages=1,
                period="month",
                guild=None,
            )
        )
        assert "Пока нет авторов" in text

    def test_lists_authors_with_counts(self):
        entries = self._make_authors(3)
        text = joined_text(
            _build_container(
                empty_kind="authors",
                entries=entries,
                page=0,
                total_pages=1,
                period="month",
                guild=None,
            )
        )
        assert "15" in text  # первый автор: 3*5
        assert "3 сообщ." in text

    def test_title_uses_period_label(self):
        text = joined_text(
            _build_container(
                empty_kind="authors",
                entries=self._make_authors(1),
                page=0,
                total_pages=1,
                period="month",
                guild=None,
                year=2024,
                month=2,
            )
        )
        assert "Топ авторов" in text
        assert "февраль 2024" in text

    def test_pagination_footer_shown_when_multiple_pages(self):
        text = joined_text(
            _build_container(
                empty_kind="authors",
                entries=self._make_authors(2),
                page=0,
                total_pages=3,
                period="month",
                guild=None,
            )
        )
        assert "Страница 1 из 3" in text


class TestPaginationViewWithAuthors:
    """View должен корректно рендерить и топ авторов, и топ сообщений."""

    @pytest.mark.asyncio
    async def test_renders_authors_when_entries_are_authors(self):
        entries = [AuthorLeaderboardEntry(author_id=100, total_reactions=10, message_count=2)]
        view = TopReactionsView(
            entries=entries,
            period="month",
            per_page=10,
            guild=None,
            invoker_id=1,
            timeout=60,
        )
        assert "Топ авторов" in joined_text(view)

    @pytest.mark.asyncio
    async def test_renders_messages_when_entries_are_messages(self):
        entries = [
            LeaderboardEntry(
                message_id=1,
                channel_id=1,
                author_id=1,
                content="hi",
                jump_url="https://x/1",
                posted_at=datetime(2024, 1, 1, tzinfo=UTC),
                reactor_count=3,
                is_historical=False,
            )
        ]
        view = TopReactionsView(
            entries=entries,
            period="month",
            per_page=10,
            guild=None,
            invoker_id=1,
            timeout=60,
        )
        assert "Топ сообщений" in joined_text(view)


@pytest.mark.parametrize(
    ("kind", "title", "subject"),
    [("messages", "🏆 Топ сообщений", "сообщений"), ("authors", "👑 Топ авторов", "авторов")],
)
async def test_empty_leaderboard_is_static(kind, title, subject):
    view = leaderboard_view([], kind=kind, period="all", guild=None, invoker_id=1)
    assert view.timeout is None
    assert joined_text(view) == (
        f"## {title} · всё время\n*Пока нет {subject} с реакциями за этот период.*"
    )
    assert not any(isinstance(c, discord.ui.Button) for c in view.walk_children())


async def test_buttons_follow_page_and_preserve_custom_ids():
    limit = get_settings().top_reactions.per_page
    guild = MagicMock(spec=discord.Guild)
    guild.get_member.return_value = None
    view = leaderboard_view(
        [AuthorLeaderboardEntry(uid, 10, 2) for uid in range(1, limit + 2)],
        kind="authors",
        period="month",
        guild=guild,
        invoker_id=123,
    )
    assert view.timeout == get_settings().top_reactions.view_timeout
    buttons = [c for c in view.walk_children() if isinstance(c, discord.ui.Button)]
    assert [(button.custom_id, button.label, button.disabled) for button in buttons] == [
        ("top_reactions_prev", "⬅️ Назад", True),
        ("top_reactions_next", "Вперёд ➡️", False),
    ]
    interaction = MagicMock(spec=discord.Interaction)
    interaction.response.edit_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    prev, nxt = buttons
    await nxt.callback(interaction)
    assert view.current_page == 1
    assert not prev.disabled and nxt.disabled
    assert f"`#{limit + 1}` <@{limit + 1}>" in joined_text(view)
    await nxt.callback(interaction)
    interaction.response.defer.assert_awaited_once()
    await prev.callback(interaction)
    assert view.current_page == 0
    assert prev.disabled and not nxt.disabled
    await view.on_timeout()
    assert prev.disabled and nxt.disabled


async def test_monthly_report_uses_first_page_and_has_no_buttons():
    entries = [
        LeaderboardEntry(
            message_id=i,
            channel_id=1,
            author_id=5,
            content=f"текст {i}",
            jump_url=f"https://x/{i}",
            posted_at=datetime(2026, 12, 1, tzinfo=UTC),
            reactor_count=3,
            is_historical=False,
        )
        for i in range(2)
    ]
    guild = MagicMock(spec=discord.Guild)
    guild.get_member.return_value.mention = "<@5>"
    view = monthly_report_view(entries, guild=guild, per_page=1, year=2026, month=12)
    assert view.timeout is None
    assert joined_text(view) == (
        "📊 Ежемесячный отчёт по реакциям за **декабрь 2026**\n"
        "## 🏆 Топ сообщений · декабрь 2026\n"
        "🥇 **3** реакций • <@5>\n> текст 0  •  [перейти ↗](https://x/0)\n"
        "-# Страница 1 из 2"
    )
    assert not any(isinstance(c, discord.ui.Button) for c in view.walk_children())
