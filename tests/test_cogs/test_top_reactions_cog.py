"""Тесты для TopReactionsCog — листенеры реакций и команда /topreactions."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.top_reactions import TopReactionsCog
from config import get_settings
from utils.top_reactions_data_manager import AuthorLeaderboardEntry, LeaderboardEntry
from utils.ui.testing import joined_text
from utils.ui.top_reactions import TopReactionsView


@pytest.fixture
def mock_manager():
    """Полностью замокированный TopReactionsDataManager."""
    m = MagicMock()
    m.upsert_message = AsyncMock()
    m.add_reactor = AsyncMock(return_value=True)
    m.remove_reactor = AsyncMock(return_value=True)
    m.remove_all_reactors_for_message = AsyncMock(return_value=0)
    m.remove_emoji_for_message = AsyncMock(return_value=0)
    m.message_exists = AsyncMock(return_value=False)
    m.mark_deleted = AsyncMock()
    m.get_leaderboard = AsyncMock(return_value=[])
    m.get_top_authors = AsyncMock(return_value=[])
    return m


@pytest.fixture
def cog(mock_bot, mock_manager):
    """Экземпляр кога с замоканным менеджером."""
    with patch("cogs.top_reactions.TopReactionsDataManager", return_value=mock_manager):
        c = TopReactionsCog(mock_bot)
    c.manager = mock_manager
    return c


def _make_payload(*, user_id: int, message_id: int, channel_id: int, emoji: str = "👍"):
    """Создаёт мок RawReactionActionEvent."""
    payload = MagicMock(spec=discord.RawReactionActionEvent)
    payload.user_id = user_id
    payload.message_id = message_id
    payload.channel_id = channel_id
    payload.emoji = MagicMock()
    payload.emoji.__str__ = lambda self: emoji
    return payload


class TestCogInit:
    def test_cog_initializes(self, mock_bot):
        with patch("cogs.top_reactions.TopReactionsDataManager"):
            c = TopReactionsCog(mock_bot)
        assert c.bot == mock_bot
        assert c.cog_name == "TopReactions"

    def test_cog_registers_command(self, cog):
        names = [cmd.name for cmd in cog.get_commands()]
        assert "topreactions" in names
        assert "topauthors" in names

    @pytest.mark.asyncio
    async def test_on_ready_starts_monthly_report_once(self, cog):
        with (
            patch.object(cog.monthly_report, "is_running", side_effect=[False, True]),
            patch.object(cog.monthly_report, "start") as mock_start,
        ):
            await cog.on_ready()
            await cog.on_ready()

        mock_start.assert_called_once_with()


class TestReactionAdd:
    @pytest.mark.asyncio
    async def test_ignores_bot_reactions(self, cog, mock_bot):
        bot_id = mock_bot.user.id
        payload = _make_payload(user_id=bot_id, message_id=1, channel_id=2)
        await cog.on_raw_reaction_add(payload)
        cog.manager.add_reactor.assert_not_called()
        cog.manager.message_exists.assert_not_called()

    @pytest.mark.asyncio
    async def test_known_message_just_adds_reactor(self, cog):
        cog.manager.message_exists.return_value = True
        payload = _make_payload(user_id=42, message_id=100, channel_id=200, emoji="🔥")
        await cog.on_raw_reaction_add(payload)
        cog.manager.add_reactor.assert_called_once_with(message_id=100, user_id=42, emoji="🔥")

    @pytest.mark.asyncio
    async def test_unknown_message_triggers_backfill(self, cog, mock_bot):
        """При реакции на незнакомое сообщение должен сработать fetch + backfill."""
        cog.manager.message_exists.return_value = False

        # Готовим fake-канал с fetch_message
        fake_message = MagicMock(spec=discord.Message)
        fake_message.id = 100
        fake_message.channel = MagicMock()
        fake_message.channel.id = 200
        fake_message.author = MagicMock()
        fake_message.author.id = 42
        fake_message.content = "test"
        fake_message.jump_url = "https://discord.com/x/100"
        fake_message.created_at = datetime(2024, 1, 1, tzinfo=UTC)
        fake_message.reactions = []  # пустой список реакций

        fake_channel = MagicMock(spec=discord.TextChannel)
        fake_channel.fetch_message = AsyncMock(return_value=fake_message)
        mock_bot.get_channel = MagicMock(return_value=fake_channel)

        payload = _make_payload(user_id=42, message_id=100, channel_id=200)
        await cog.on_raw_reaction_add(payload)

        cog.manager.upsert_message.assert_called_once()
        # add_reactor НЕ должен быть вызван напрямую (backfill сам всё делает)
        cog.manager.add_reactor.assert_not_called()

    @pytest.mark.asyncio
    async def test_fetch_message_not_found(self, cog, mock_bot):
        """Если fetch_message бросает NotFound — игнорируем."""
        cog.manager.message_exists.return_value = False

        fake_channel = MagicMock(spec=discord.TextChannel)
        fake_channel.fetch_message = AsyncMock(side_effect=discord.NotFound(MagicMock(), "x"))
        mock_bot.get_channel = MagicMock(return_value=fake_channel)

        payload = _make_payload(user_id=42, message_id=100, channel_id=200)
        # Не должно бросить
        await cog.on_raw_reaction_add(payload)
        cog.manager.upsert_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_channel_not_found(self, cog, mock_bot):
        """Если канал не найден — игнорируем."""
        cog.manager.message_exists.return_value = False
        mock_bot.get_channel = MagicMock(return_value=None)
        mock_bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(), "x"))

        payload = _make_payload(user_id=42, message_id=100, channel_id=200)
        await cog.on_raw_reaction_add(payload)
        cog.manager.upsert_message.assert_not_called()


class TestReactionRemove:
    @pytest.mark.asyncio
    async def test_ignores_bot(self, cog, mock_bot):
        payload = _make_payload(user_id=mock_bot.user.id, message_id=1, channel_id=2)
        await cog.on_raw_reaction_remove(payload)
        cog.manager.remove_reactor.assert_not_called()

    @pytest.mark.asyncio
    async def test_removes_specific_reactor(self, cog):
        payload = _make_payload(user_id=42, message_id=100, channel_id=200, emoji="🔥")
        await cog.on_raw_reaction_remove(payload)
        cog.manager.remove_reactor.assert_called_once_with(message_id=100, user_id=42, emoji="🔥")


class TestReactionClear:
    @pytest.mark.asyncio
    async def test_clear_all_reactions(self, cog):
        payload = MagicMock(spec=discord.RawReactionClearEvent)
        payload.message_id = 100
        await cog.on_raw_reaction_clear(payload)
        cog.manager.remove_all_reactors_for_message.assert_called_once_with(100)

    @pytest.mark.asyncio
    async def test_clear_emoji(self, cog):
        payload = MagicMock(spec=discord.RawReactionClearEmojiEvent)
        payload.message_id = 100
        payload.emoji = MagicMock()
        payload.emoji.__str__ = lambda self: "🔥"
        await cog.on_raw_reaction_clear_emoji(payload)
        cog.manager.remove_emoji_for_message.assert_called_once_with(100, "🔥")


class TestMessageDelete:
    @pytest.mark.asyncio
    async def test_marks_deleted(self, cog):
        payload = MagicMock(spec=discord.RawMessageDeleteEvent)
        payload.message_id = 100
        await cog.on_raw_message_delete(payload)
        cog.manager.mark_deleted.assert_called_once_with(100)


class TestExcludedMessageIds:
    """Тесты сборки чёрного списка id для get_leaderboard."""

    def _settings_with(
        self,
        *,
        ignored_message_ids: list[int],
        ignore_role_reaction: bool,
    ) -> MagicMock:
        s = MagicMock()
        s.top_reactions.ignored_message_ids = ignored_message_ids
        s.top_reactions.ignore_role_reaction_message = ignore_role_reaction
        return s

    @pytest.mark.asyncio
    async def test_only_yaml_when_role_reaction_disabled(self, cog):
        cog.role_reaction_manager = MagicMock()
        cog.role_reaction_manager.get_message_info = AsyncMock(return_value=(1, 999))
        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        with patch(
            "cogs.top_reactions.get_settings",
            return_value=self._settings_with(
                ignored_message_ids=[100, 200],
                ignore_role_reaction=False,
            ),
        ):
            result = await cog._build_excluded_message_ids(guild)
        assert result == {100, 200}
        cog.role_reaction_manager.get_message_info.assert_not_called()

    @pytest.mark.asyncio
    async def test_combines_yaml_and_role_reaction_message(self, cog):
        cog.role_reaction_manager = MagicMock()
        cog.role_reaction_manager.get_message_info = AsyncMock(return_value=(1, 999))
        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        with patch(
            "cogs.top_reactions.get_settings",
            return_value=self._settings_with(
                ignored_message_ids=[100],
                ignore_role_reaction=True,
            ),
        ):
            result = await cog._build_excluded_message_ids(guild)
        assert result == {100, 999}

    @pytest.mark.asyncio
    async def test_role_reaction_message_not_set_is_safe(self, cog):
        cog.role_reaction_manager = MagicMock()
        cog.role_reaction_manager.get_message_info = AsyncMock(return_value=None)
        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        with patch(
            "cogs.top_reactions.get_settings",
            return_value=self._settings_with(
                ignored_message_ids=[],
                ignore_role_reaction=True,
            ),
        ):
            result = await cog._build_excluded_message_ids(guild)
        assert result == set()

    @pytest.mark.asyncio
    async def test_role_reaction_lookup_error_does_not_crash(self, cog):
        cog.role_reaction_manager = MagicMock()
        cog.role_reaction_manager.get_message_info = AsyncMock(side_effect=Exception("db down"))
        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        with patch(
            "cogs.top_reactions.get_settings",
            return_value=self._settings_with(
                ignored_message_ids=[42],
                ignore_role_reaction=True,
            ),
        ):
            result = await cog._build_excluded_message_ids(guild)
        # Только yaml-список — ошибка при чтении role-реакций не валит выдачу.
        assert result == {42}

    @pytest.mark.asyncio
    async def test_no_guild_means_no_role_reaction_lookup(self, cog):
        cog.role_reaction_manager = MagicMock()
        cog.role_reaction_manager.get_message_info = AsyncMock(return_value=(1, 999))
        with patch(
            "cogs.top_reactions.get_settings",
            return_value=self._settings_with(
                ignored_message_ids=[7],
                ignore_role_reaction=True,
            ),
        ):
            result = await cog._build_excluded_message_ids(None)
        assert result == {7}
        cog.role_reaction_manager.get_message_info.assert_not_called()


class TestMonthlyReportTask:
    """Тесты автоматической ежемесячной задачи."""

    @pytest.mark.asyncio
    async def test_skips_when_not_first_day_of_month(self, cog):
        """tasks.loop с time= триггерится каждый день — мы фильтруем по 1-му числу."""
        with patch("cogs.top_reactions.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2024, 5, 15, 12, 0, tzinfo=UTC)
            cog._send_monthly_top_messages_report = AsyncMock()
            await cog.monthly_report()
        cog._send_monthly_top_messages_report.assert_not_called()

    @pytest.mark.asyncio
    async def test_runs_for_previous_month_on_first_day(self, cog):
        with patch("cogs.top_reactions.datetime") as mock_dt:
            # МСК — 1 июня 2024
            mock_dt.now.return_value = datetime(2024, 6, 1, 12, 0, tzinfo=UTC)
            cog._send_monthly_top_messages_report = AsyncMock()
            await cog.monthly_report()
        cog._send_monthly_top_messages_report.assert_awaited_once_with(2024, 5)

    @pytest.mark.asyncio
    async def test_january_first_wraps_to_previous_year_december(self, cog):
        with patch("cogs.top_reactions.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
            cog._send_monthly_top_messages_report = AsyncMock()
            await cog.monthly_report()
        cog._send_monthly_top_messages_report.assert_awaited_once_with(2024, 12)


@pytest.mark.parametrize("entry_point", ["command", "monthly"])
async def test_message_leaderboards_only_query_public_channels(
    cog, mock_context, mock_guild, mock_text_channel, entry_point: str
):
    public = MagicMock(spec=discord.TextChannel)
    public.id = 10
    public.permissions_for.return_value = discord.Permissions(
        view_channel=True, read_message_history=True
    )
    public.overwrites = {}
    private = MagicMock(spec=discord.TextChannel)
    private.id = 20
    private.permissions_for.return_value = discord.Permissions(view_channel=False)
    private.overwrites = {}
    mock_guild.channels = [public, private]
    mock_guild.threads = []
    mock_context.guild = mock_guild
    mock_context.interaction = None
    mock_text_channel.guild = mock_guild
    cog.bot.get_channel.return_value = mock_text_channel
    cog._build_excluded_message_ids = AsyncMock(return_value=set())
    mock_context.send = AsyncMock()

    if entry_point == "command":
        await cog.top_reactions.callback.__wrapped__(cog, mock_context)
    else:
        await cog._send_monthly_top_messages_report(2026, 8)

    cog.manager.get_leaderboard.assert_awaited_once()
    assert cog.manager.get_leaderboard.await_args.kwargs["allowed_channel_ids"] == {10}


@pytest.mark.parametrize("kind", ["messages", "authors", "empty"])
async def test_leaderboard_sends_without_mentions(cog, kind):
    ctx = MagicMock()
    ctx.guild = None
    ctx.author.id = 1
    ctx.send = AsyncMock()
    entries = []
    if kind == "messages":
        entries = [
            LeaderboardEntry(
                message_id=1,
                channel_id=2,
                author_id=3,
                content="@everyone <@4> <@&5>",
                jump_url="https://discord.com/channels/1/2/1",
                posted_at=datetime(2024, 5, 10, tzinfo=UTC),
                reactor_count=4,
                is_historical=False,
            )
        ]
    elif kind == "authors":
        entries = [AuthorLeaderboardEntry(author_id=3, total_reactions=4, message_count=1)]

    ctx.interaction = None
    cog._build_excluded_message_ids = AsyncMock(return_value=set())
    if kind == "authors":
        cog.manager.get_top_authors.return_value = entries
        await cog.top_authors.callback.__wrapped__(cog, ctx, all_time=True)
    else:
        cog.manager.get_leaderboard.return_value = entries
        await cog.top_reactions.callback.__wrapped__(cog, ctx, all_time=True)

    call = ctx.send.await_args
    view = call.kwargs["view"]
    if entries:
        assert isinstance(view, TopReactionsView)
        assert view.message is ctx.send.return_value
    else:
        assert view.timeout is None
    assert call.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    if kind == "messages":
        assert "@everyone <@4> <@&5>" in joined_text(call.kwargs["view"])


class TestSendMonthlyReport:
    """Юнит-тесты на _send_monthly_top_messages_report."""

    @pytest.mark.asyncio
    async def test_returns_false_when_channel_not_found(self, cog):
        cog.bot.get_channel = MagicMock(return_value=None)
        cog.bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(), "x"))
        result = await cog._send_monthly_top_messages_report(2024, 5)
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_when_no_entries(self, cog):
        channel = MagicMock(spec=discord.TextChannel)
        channel.guild = MagicMock(spec=discord.Guild)
        channel.send = AsyncMock()
        cog.bot.get_channel = MagicMock(return_value=channel)
        cog._build_excluded_message_ids = AsyncMock(return_value=set())
        cog.manager.get_leaderboard = AsyncMock(return_value=[])

        result = await cog._send_monthly_top_messages_report(2024, 5)
        assert result is False
        channel.send.assert_not_called()

    @pytest.mark.asyncio
    async def test_sends_embed_when_entries_found(self, cog):
        channel = MagicMock(spec=discord.TextChannel)
        channel.guild = MagicMock(spec=discord.Guild)
        channel.guild.get_member = MagicMock(return_value=None)
        channel.send = AsyncMock()
        cog.bot.get_channel = MagicMock(return_value=channel)
        cog._build_excluded_message_ids = AsyncMock(return_value=set())
        cog.manager.get_leaderboard = AsyncMock(
            return_value=[
                LeaderboardEntry(
                    message_id=1,
                    channel_id=1,
                    author_id=10,
                    content="hi",
                    jump_url="https://x/1",
                    posted_at=datetime(2024, 5, 10, tzinfo=UTC),
                    reactor_count=4,
                    is_historical=False,
                )
            ]
        )

        result = await cog._send_monthly_top_messages_report(2024, 5)
        assert result is True
        channel.send.assert_awaited_once()
        # CV2: отправляется LayoutView (без content/embed), шапка отчёта — внутри.
        call = channel.send.await_args
        assert "embed" not in call.kwargs
        assert "content" not in call.kwargs
        assert "май 2024" in joined_text(call.kwargs["view"])
        assert call.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()

    @pytest.mark.asyncio
    async def test_passes_year_month_to_data_manager(self, cog):
        channel = MagicMock(spec=discord.TextChannel)
        channel.guild = MagicMock(spec=discord.Guild)
        channel.send = AsyncMock()
        cog.bot.get_channel = MagicMock(return_value=channel)
        cog._build_excluded_message_ids = AsyncMock(return_value={42})
        cog.manager.get_leaderboard = AsyncMock(return_value=[])

        await cog._send_monthly_top_messages_report(2023, 11)
        cog.manager.get_leaderboard.assert_awaited_once()
        kwargs = cog.manager.get_leaderboard.await_args.kwargs
        assert kwargs["period"] == "month"
        assert kwargs["year"] == 2023
        assert kwargs["month"] == 11
        assert kwargs["excluded_message_ids"] == {42}


@pytest.mark.parametrize("command", ["top_reactions", "top_authors"])
@pytest.mark.parametrize(
    ("args", "period", "year", "month"),
    [
        ({}, "month", None, None),
        ({"month": 12}, "month", None, 12),
        ({"year": 2025}, "month", 2025, None),
        ({"month": 12, "year": 2025}, "month", 2025, 12),
        ({"month": 12, "year": 2025, "all_time": True}, "all", None, None),
    ],
)
async def test_manual_rankings_preserve_period_and_filters(
    cog, mock_context, mock_guild, command, args, period, year, month
):
    mock_context.interaction = MagicMock()
    mock_context.guild = mock_guild
    mock_context.send = AsyncMock()
    mock_context.defer = AsyncMock()
    cog._build_excluded_message_ids = AsyncMock(return_value={1})
    cog._bot_user_ids = MagicMock(return_value={2})
    with patch("cogs.top_reactions.public_message_channel_ids", return_value={3}) as channels:
        await getattr(cog, command).callback.__wrapped__(cog, mock_context, **args)

    mock_context.defer.assert_awaited_once()
    messages = command == "top_reactions"
    if messages:
        channels.assert_called_once_with(mock_guild)
        cog.manager.get_top_authors.assert_not_awaited()
        query = cog.manager.get_leaderboard
    else:
        channels.assert_not_called()
        cog.manager.get_leaderboard.assert_not_awaited()
        query = cog.manager.get_top_authors
    cfg = get_settings().top_reactions
    query.assert_awaited_once_with(
        period=period,
        limit=cfg.all_time_top,
        year=year,
        month=month,
        allowed_channel_ids={3} if messages else None,
        excluded_message_ids={1},
        excluded_user_ids={2},
        ignore_self_reactions=cfg.ignore_self_reactions,
    )
    view = mock_context.send.await_args.kwargs["view"]
    assert ("Топ сообщений" if messages else "Топ авторов") in joined_text(view)


@pytest.mark.parametrize("command", ["top_reactions", "top_authors"])
@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"month": 13}, "Месяц должен быть от 1 до 12."),
        ({"year": 1999, "all_time": True}, "Год должен быть в диапазоне 2000–2100."),
    ],
)
async def test_invalid_manual_period_stops_before_query(cog, mock_context, command, args, error):
    mock_context.interaction = None
    mock_context.defer = AsyncMock()
    with patch("cogs.top_reactions.safe_send_error") as send_error:
        await getattr(cog, command).callback.__wrapped__(cog, mock_context, **args)
    send_error.assert_awaited_once_with(mock_context, error)
    mock_context.defer.assert_not_awaited()
    cog.manager.get_leaderboard.assert_not_awaited()
    cog.manager.get_top_authors.assert_not_awaited()
