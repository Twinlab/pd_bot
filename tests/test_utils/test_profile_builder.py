"""Тесты сборщика данных интерактивного профиля."""

import asyncio
from contextlib import nullcontext
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from utils.activity_data_manager import ActivityDataManager
from utils.models import DailyActivity, DailyUserStats, MonthlyActivity, MonthlyUserStats
from utils.profile.builder import (
    ProfilePeriod,
    ProfileStatsBuilder,
)
from utils.profile_accounts_data_manager import ProfileAccountsDataManager
from utils.time_utils import MOSCOW_TZ
from utils.top_reactions_data_manager import (
    AuthorLeaderboardEntry,
    LeaderboardEntry,
    TopReactionsDataManager,
)
from utils.user_stats_data_manager import UserStatsDataManager, UserTotals


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        top_reactions=SimpleNamespace(
            ignored_message_ids=[999],
            ignore_self_reactions=True,
        ),
        user_stats=SimpleNamespace(data_since="2024-01-15"),
    )


def _builder() -> tuple[
    ProfileStatsBuilder,
    MagicMock,
    MagicMock,
    MagicMock,
    MagicMock,
]:
    activity = MagicMock(spec=ActivityDataManager)
    user_stats = MagicMock(spec=UserStatsDataManager)
    reactions = MagicMock(spec=TopReactionsDataManager)
    links = MagicMock(spec=ProfileAccountsDataManager)
    builder = ProfileStatsBuilder(
        activity_manager=activity,
        user_stats_manager=user_stats,
        reactions_manager=reactions,
        links_manager=links,
    )
    return builder, activity, user_stats, reactions, links


class TestProfilePeriod:
    """Тесты периода профиля."""

    def test_current_month_uses_moscow_timezone(self) -> None:
        now = datetime(2026, 6, 30, 21, 30, tzinfo=UTC)

        period = ProfilePeriod.current_month(now)

        assert period == ProfilePeriod("month", 2026, 7)
        assert period.label == "Июль 2026"

    @pytest.mark.parametrize(
        "period",
        [
            ("month", 2026, 13),
            ("year", None, None),
            ("year", 2026, 7),
            ("all", 2026, None),
        ],
    )
    def test_rejects_invalid_combinations(
        self,
        period: tuple[str, int | None, int | None],
    ) -> None:
        with pytest.raises(ValueError):
            ProfilePeriod(*period)  # type: ignore[arg-type]


class TestProfileStatsBuilder:
    """Тесты объединения локальных источников профиля."""

    @pytest.mark.asyncio
    async def test_build_stats_calculates_ranks(self) -> None:
        builder, activity, user_stats, reactions, _ = _builder()
        activity.get_profile_games = AsyncMock(
            return_value={"Dota 2": 4200, "Counter-Strike 2": 1200}
        )
        user_stats.get_profile_totals = AsyncMock(
            return_value={
                1: UserTotals(1, 15, 150),
                2: UserTotals(2, 20, 10),
                3: UserTotals(3, 100, 1000),
            }
        )
        reactions.get_top_authors = AsyncMock(
            return_value=[
                AuthorLeaderboardEntry(2, 50, 5),
                AuthorLeaderboardEntry(1, 10, 2),
                AuthorLeaderboardEntry(3, 5, 1),
            ]
        )
        period = ProfilePeriod("month", 2026, 7)

        with (
            patch("utils.profile.builder.get_settings", return_value=_settings()),
            patch("utils.profile.builder.in_transaction", return_value=nullcontext()),
        ):
            stats = await builder.build_stats(
                user_id=1,
                period=period,
                eligible_user_ids={1, 2},
                current_game="Dota 2",
            )

        assert stats.messages == 15
        assert stats.voice_seconds == 150
        assert stats.reactions == 10
        assert stats.top_games == [("Dota 2", 4200), ("Counter-Strike 2", 1200)]
        assert stats.message_rank == 2
        assert stats.voice_rank == 1
        assert stats.reaction_rank == 2
        assert stats.current_game == "Dota 2"
        assert stats.data_since == "2024-01-15"
        activity.get_profile_games.assert_awaited_once_with(1, year=2026, month=7)
        user_stats.get_profile_totals.assert_awaited_once_with(year=2026, month=7, user_id=None)
        reactions.get_top_authors.assert_awaited_once_with(
            "month",
            1000,
            author_id=None,
            year=2026,
            month=7,
            excluded_message_ids={999},
            ignore_self_reactions=True,
            timezone=MOSCOW_TZ,
        )

    async def test_personal_profile_only_requests_its_owner(self) -> None:
        builder, activity, user_stats, reactions, _ = _builder()
        activity.get_profile_games.return_value = {}
        user_stats.get_profile_totals.return_value = {1: UserTotals(1, 15, 150)}
        reactions.get_top_authors.return_value = [AuthorLeaderboardEntry(1, 10, 2)]
        with (
            patch("utils.profile.builder.get_settings", return_value=_settings()),
            patch("utils.profile.builder.in_transaction", return_value=nullcontext()),
        ):
            stats = await builder.build_stats(
                user_id=1, period=ProfilePeriod("year", 2026), eligible_user_ids={1}
            )

        user_stats.get_profile_totals.assert_awaited_once_with(year=2026, month=None, user_id=1)
        reactions.get_top_authors.assert_awaited_once_with(
            "year",
            1,
            author_id=1,
            year=2026,
            month=None,
            excluded_message_ids={999},
            ignore_self_reactions=True,
            timezone=MOSCOW_TZ,
        )
        assert (stats.messages, stats.voice_seconds, stats.reactions) == (15, 150, 10)
        assert (stats.message_rank, stats.voice_rank, stats.reaction_rank) == (1, 1, 1)

    @pytest.mark.asyncio
    async def test_build_moments_filters_by_profile_owner(self) -> None:
        builder, _, _, reactions, _ = _builder()
        reactions.get_leaderboard = AsyncMock(
            return_value=[
                LeaderboardEntry(
                    message_id=10,
                    channel_id=20,
                    author_id=1,
                    content="Лучший момент",
                    jump_url="https://discord.com/channels/1/20/10",
                    posted_at=datetime(2026, 7, 1, tzinfo=UTC),
                    reactor_count=7,
                    is_historical=False,
                )
            ]
        )
        period = ProfilePeriod("year", 2026)

        with patch("utils.profile.builder.get_settings", return_value=_settings()):
            moments = await builder.build_moments(
                user_id=1, period=period, allowed_channel_ids={20}, limit=3
            )

        assert [(moment.content, moment.reactions) for moment in moments] == [("Лучший момент", 7)]
        reactions.get_leaderboard.assert_awaited_once_with(
            "year",
            3,
            year=2026,
            month=None,
            author_id=1,
            allowed_channel_ids={20},
            excluded_message_ids={999},
            ignore_self_reactions=True,
            timezone=MOSCOW_TZ,
        )

    @pytest.mark.asyncio
    async def test_build_accounts_does_not_call_external_apis(self) -> None:
        builder, _, _, _, links = _builder()
        links.get_dota_ids.return_value = [12345]
        links.get_faceit_links.return_value = [
            SimpleNamespace(faceit_player_id="faceit-id", nickname="Player One")
        ]

        accounts = await builder.build_accounts(1)

        links.get_dota_ids.assert_awaited_once_with(1)
        links.get_faceit_links.assert_awaited_once_with(1)
        assert accounts.dota_ids == (12345,)
        assert accounts.faceit[0].player_id == "faceit-id"
        assert accounts.faceit[0].nickname == "Player One"


async def test_profile_reads_one_snapshot_while_midnight_transfer_waits(stats_db) -> None:
    day = date(2026, 12, 31)
    await DailyActivity.create(
        date=day.isoformat(), discord_user_id=42, game_name="Dota 2", seconds_played_today=600
    )
    await DailyUserStats.create(
        date=day.isoformat(), discord_user_id=42, messages=15, voice_seconds=300
    )
    builder = ProfileStatsBuilder()
    read_games = builder.activity_manager.get_profile_games
    games_read = asyncio.Event()
    transfer_started = asyncio.Event()

    async def pause_before_counters(*args, **kwargs):
        result = await read_games(*args, **kwargs)
        games_read.set()
        await transfer_started.wait()
        return result

    async def transfer() -> None:
        await games_read.wait()
        transfer_started.set()
        # Позднее сообщение входит в следующий снимок, когда текущий уже прочитал игры.
        await builder.user_stats_manager.add_message(42, target_date=day)
        assert await builder.activity_manager.transfer_daily_to_monthly(day)
        assert await builder.user_stats_manager.transfer_daily_to_monthly(day)

    period = ProfilePeriod("month", 2026, 12)
    with patch.object(
        builder.activity_manager, "get_profile_games", side_effect=pause_before_counters
    ):
        async with asyncio.timeout(5):
            stats, _ = await asyncio.gather(
                builder.build_stats(user_id=42, period=period), transfer()
            )
    assert (stats.messages, stats.voice_seconds, stats.top_games) == (
        15,
        300,
        [("Dota 2", 600)],
    )
    after = await builder.build_stats(user_id=42, period=period)
    assert (after.messages, after.voice_seconds, after.top_games) == (
        16,
        stats.voice_seconds,
        stats.top_games,
    )


@pytest.mark.parametrize("source", ["games", "messages"])
async def test_first_two_increments_during_archive_are_both_in_profile(stats_db, source) -> None:
    """Перенос между созданием строки и обработкой конфликта не теряет вторую запись."""
    day = date(2026, 12, 31)
    builder = ProfileStatsBuilder()
    if source == "games":
        manager = builder.activity_manager
        first = manager.update_activity(42, "Dota 2", 60, target_date=day)
        second = manager.update_activity(42, "Dota 2", 40, target_date=day)
    else:
        manager = builder.user_stats_manager
        first = manager.add_voice_seconds(42, 60, target_date=day)
        second = manager.add_message(42, target_date=day)

    async with asyncio.timeout(5):
        # Оба запроса встают в очередь SQLite перед переносом. Если запись
        # разбита на UPDATE и INSERT, перенос может опередить повторный UPDATE.
        async with stats_db.acquire_connection():
            writes = asyncio.gather(first, second)
            await asyncio.sleep(0)
        async with stats_db.acquire_connection():
            transfer = asyncio.create_task(manager.transfer_daily_to_monthly(day))
            await asyncio.sleep(0)
        await writes
        assert await transfer
        assert await manager.transfer_daily_to_monthly(day)

    stats = await builder.build_stats(user_id=42, period=ProfilePeriod("year", 2026))
    if source == "games":
        assert stats.top_games == [("Dota 2", 100)]
    else:
        assert (stats.messages, stats.voice_seconds) == (1, 60)


@pytest.mark.parametrize(
    ("period", "first_game", "ranks"),
    [
        (ProfilePeriod("month", 2026, 12), "Z", [1, 2, 3, 4]),
        (ProfilePeriod("year", 2026), "A", [2, 1, 3, 4]),
        (ProfilePeriod("all"), "A", [2, 1, 4, 3]),
    ],
)
async def test_profile_preserves_tie_order(stats_db, period, first_game, ranks):
    for uid in (4, 3):
        await MonthlyUserStats.create(
            discord_user_id=uid, year=2026, month=12, messages=1, voice_seconds=60
        )
    for uid in (2, 1):
        await DailyUserStats.create(
            discord_user_id=uid, date="2026-12-01", messages=1, voice_seconds=60
        )
    for name in ("Z", "A"):
        await MonthlyActivity.create(
            discord_user_id=4, year=2026, month=12, game_name=name, total_seconds_in_month=90
        )

    builder = ProfileStatsBuilder()
    stats = [await builder.build_stats(user_id=uid, period=period) for uid in (4, 3, 2, 1)]
    assert [entry.message_rank for entry in stats] == ranks
    assert [entry.voice_rank for entry in stats] == ranks
    assert stats[0].favorite_game == (first_game, 90)
