"""Тесты пограничной логики голосовой статистики."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import discord
import pytest

from cogs.user_stats import UserStatsTracker, _VoiceSession
from config import get_settings
from utils.user_stats_data_manager import UserTotals
from utils.wrapped.delivery import DeliveryResult, WrappedDelivery, WrappedPeriod
from utils.wrapped_data_manager import MonthlySnapshot


@pytest.fixture
def delivery_tracker():
    with patch("discord.ext.tasks.Loop.start"):
        tracker = UserStatsTracker(MagicMock(guilds=[MagicMock(unavailable=False)]))
    tracker.bot.get_cog.return_value = None
    tracker.wrapped_delivery = MagicMock()
    return tracker


async def test_wrapped_scheduler_keeps_directions_independent(delivery_tracker):
    tracker = delivery_tracker
    tracker.wrapped_delivery.due_periods = AsyncMock(
        return_value=[
            WrappedPeriod(kind="monthly", year=2026, month=11),
            WrappedPeriod(kind="yearly", year=2026),
            WrappedPeriod(kind="personal", year=2026),
        ]
    )
    tracker._post_server_wrapped = AsyncMock(
        side_effect=[RuntimeError("monthly"), DeliveryResult.SENT]
    )
    tracker._broadcast_personal_wrapped = AsyncMock()
    await UserStatsTracker.wrapped_scheduler.coro(tracker)
    assert tracker._post_server_wrapped.await_count == 2
    tracker._broadcast_personal_wrapped.assert_awaited_once_with(2026)


@pytest.mark.parametrize("reason", ["disconnect", "guild", "voice", "games"])
async def test_wrapped_waits_for_current_stats_and_guild(delivery_tracker, reason):
    tracker = delivery_tracker
    period = WrappedPeriod(kind="personal", year=2026)
    tracker.wrapped_delivery.due_periods = AsyncMock(return_value=[period])
    tracker._broadcast_personal_wrapped = AsyncMock()
    if reason == "disconnect":
        await tracker.on_disconnect()
    elif reason == "guild":
        tracker.bot.guilds[0].unavailable = True
    elif reason == "voice":
        tracker._pending_voice = {(123, date(2026, 12, 31)): 90}
    else:
        tracker.bot.get_cog.return_value = SimpleNamespace(reports_ready=False)
    await UserStatsTracker.wrapped_scheduler.coro(tracker)
    tracker._broadcast_personal_wrapped.assert_not_awaited()

    tracker._pending_voice.clear()
    tracker.bot.guilds[0].unavailable = False
    tracker.bot.get_cog.return_value = SimpleNamespace(reports_ready=True)
    await tracker.on_resumed()
    await UserStatsTracker.wrapped_scheduler.coro(tracker)
    tracker._broadcast_personal_wrapped.assert_awaited_once_with(2026)


async def test_wrapped_scheduler_fails_closed_for_bad_journal(delivery_tracker):
    tracker = delivery_tracker
    tracker.wrapped_delivery.due_periods = AsyncMock(side_effect=ValueError("bad journal"))
    tracker._post_server_wrapped = AsyncMock()
    tracker._broadcast_personal_wrapped = AsyncMock()
    await UserStatsTracker.wrapped_scheduler.coro(tracker)
    tracker._post_server_wrapped.assert_not_awaited()
    tracker._broadcast_personal_wrapped.assert_not_awaited()


async def test_wrapped_loop_starts_on_ready_without_duplicate_on_reconnect():
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker._scan_voice_channels = AsyncMock()
    tracker.wrapped_scheduler = MagicMock()
    tracker.wrapped_scheduler.is_running.side_effect = [False, True]
    await tracker.on_ready()
    await tracker.on_ready()
    tracker.wrapped_scheduler.start.assert_called_once()
    assert tracker._scan_voice_channels.await_count == 2


@pytest.mark.parametrize("ready", [False, True])
async def test_wrapped_reload_starts_only_with_ready_client(ready):
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker.bot = MagicMock()
    tracker.bot.is_ready.return_value = ready
    tracker.wrapped_scheduler = MagicMock()
    tracker.wrapped_scheduler.is_running.return_value = False
    tracker._scan_voice_channels = AsyncMock()
    await tracker.cog_load()
    assert tracker._scan_voice_channels.await_count == int(ready)
    assert tracker.wrapped_scheduler.start.call_count == int(ready)


async def test_cog_unload_waits_for_delivery_cancellation_cleanup():
    started = asyncio.Event()
    cancelled = asyncio.Event()
    flushed = asyncio.Event()

    async def delivery():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
            await flushed.wait()

    job = asyncio.create_task(delivery())
    await started.wait()
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker.periodic_voice_save = MagicMock()
    tracker.daily_transfer = MagicMock()
    tracker.wrapped_scheduler = MagicMock()
    tracker.wrapped_scheduler.get_task.return_value = job
    tracker.wrapped_scheduler.cancel.side_effect = job.cancel
    tracker._flush_active = AsyncMock()
    unloading = asyncio.create_task(tracker.cog_unload())
    await cancelled.wait()
    assert not unloading.done()
    flushed.set()
    await unloading
    tracker._flush_active.assert_awaited_once_with(restart=False)


@pytest.mark.parametrize("interrupted", [False, True])
async def test_personal_resume_sends_only_unfinished_recipient(
    tmp_path, delivery_tracker, interrupted
):
    tracker = delivery_tracker
    tracker.bot.user.id = 42
    guild = tracker.bot.guilds[0]
    tracker.reactions_manager = MagicMock()
    tracker.reactions_manager.get_top_authors = AsyncMock(return_value=[])
    tracker._fetch_avatar = AsyncMock(return_value=None)
    tracker._footnote = MagicMock(return_value=None)
    users = {}
    for uid in (1, 2, 3):
        member = MagicMock(spec=discord.Member)
        member.id = uid
        member.bot = False
        member.display_name = f"User {uid}"
        dm = MagicMock(spec=discord.DMChannel)
        dm.id = uid + 100
        dm.send = AsyncMock(return_value=SimpleNamespace(id=uid + 1000))
        member.create_dm = AsyncMock(return_value=dm)
        users[uid] = member
    guild.get_member.side_effect = users.get
    if interrupted:

        async def disconnect(**kwargs):
            await tracker.on_disconnect()
            guild.get_member.side_effect = lambda uid: None
            return SimpleNamespace(id=1001)

        users[1].create_dm.return_value.send.side_effect = disconnect
    users[2].create_dm.return_value.send.side_effect = discord.Forbidden(
        MagicMock(status=403), "closed"
    )
    users[3].create_dm.return_value.send.side_effect = [TimeoutError(), SimpleNamespace(id=1003)]

    async def empty_history(**kwargs):
        for message in []:
            yield message

    users[3].create_dm.return_value.history.side_effect = empty_history
    snapshot = MonthlySnapshot(
        users={uid: UserTotals(uid, 100, 5 * 3600) for uid in users},
        games={},
        active_months={1: 6, 3: 6},
    )
    cfg = SimpleNamespace(data_since=None, dm_send_delay=0, schedule=SimpleNamespace(replay_2026=False))
    current = datetime(2026, 12, 31, 9, 2, tzinfo=UTC)
    with (
        patch("utils.wrapped.delivery.datetime", wraps=datetime) as clock,
        patch("cogs.user_stats.get_settings", return_value=SimpleNamespace(user_stats=cfg)),
        patch(
            "cogs.user_stats.WrappedDataManager.get_year", new=AsyncMock(return_value=snapshot)
        ) as read_year,
        patch("cogs.user_stats.WrappedDataManager.get_tyan_days", return_value={3: 60}) as days,
        patch("cogs.user_stats.render_personal_card", return_value=b"png") as render,
    ):
        clock.now.return_value = current
        tracker.wrapped_delivery = WrappedDelivery(tmp_path / "wrapped.json")
        await tracker._broadcast_personal_wrapped(2026)
        if interrupted:
            users[2].create_dm.assert_not_awaited()
            users[3].create_dm.assert_not_awaited()
            guild.get_member.side_effect = users.get
            await tracker.on_resumed()
            clock.now.return_value = current + timedelta(minutes=5)
            await tracker._broadcast_personal_wrapped(2026)
        assert read_year.await_count == days.await_count == 1 + int(interrupted)
        read_year.assert_awaited_with(2026)
        days.assert_awaited_with(2026)
        assert tracker.reactions_manager.get_top_authors.await_count == 1 + int(interrupted)
        tracker.wrapped_delivery = WrappedDelivery(tmp_path / "wrapped.json")
        clock.now.return_value = current + timedelta(minutes=10)
        await tracker._broadcast_personal_wrapped(2026)
    users[1].create_dm.return_value.send.assert_awaited_once()
    sent = users[1].create_dm.return_value.send.await_args.kwargs
    assert sent["content"] == (
        "здарова, вот твои персональные итоги года в pd room. "
        "спасибо что ты с нами и будь счастлив в новом году!"
    )
    assert sent["file"].filename == "pd-wrapped-personal-2026-1.png"
    users[2].create_dm.return_value.send.assert_awaited_once()
    assert users[3].create_dm.return_value.send.await_count == 2
    assert read_year.await_count == days.await_count == 2 + int(interrupted)
    assert tracker.reactions_manager.get_top_authors.await_count == 2 + int(interrupted)
    assert [(call.args[0].user_id, call.args[0].title) for call in render.call_args_list] == [
        (1, "глэк"),
        (2, "наш пацан"),
        (3, "в поисках той самой"),
        (3, "в поисках той самой"),
    ]


@pytest.mark.parametrize(
    "command,kwargs",
    [
        ("wrapped_monthly_command", {"year": 2026, "month": 9}),
        ("wrapped_yearly_command", {"year": 2026}),
    ],
)
async def test_manual_repeat_confirms_already_sent(command, kwargs):
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker._post_server_wrapped = AsyncMock(return_value=DeliveryResult.ALREADY_SENT)
    ctx = MagicMock()
    ctx.defer = AsyncMock()
    with patch("cogs.user_stats.safe_send", new=AsyncMock()) as send:
        await getattr(UserStatsTracker, command).callback.__wrapped__(tracker, ctx, **kwargs)
    assert "уже опубликован" in send.call_args.args[1]


@pytest.mark.asyncio
async def test_queued_voice_interval_splits_moscow_midnight() -> None:
    """Голосовые секунды по обе стороны полуночи записываются в разные даты."""
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker.stats_manager = MagicMock()
    tracker.stats_manager.add_voice_intervals = AsyncMock()

    tracker._pending_voice = {}
    tracker._queue_voice_interval(
        123,
        datetime(2026, 7, 23, 20, 59, 58, tzinfo=UTC),
        datetime(2026, 7, 23, 21, 0, 3, tzinfo=UTC),
    )

    assert await tracker._flush_pending_voice()
    tracker.stats_manager.add_voice_intervals.assert_awaited_once_with(
        {(123, date(2026, 7, 23)): 2, (123, date(2026, 7, 24)): 3}
    )


@pytest.mark.asyncio
async def test_flush_active_serializes_concurrent_jobs() -> None:
    """Полуночный и периодический flush не учитывают один голосовой интервал дважды."""
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker._voice_lock = asyncio.Lock()
    tracker.bot = MagicMock()
    tracker.bot.guilds = [MagicMock(unavailable=False, members=[])]
    tracker.stats_manager = MagicMock()
    write_started = asyncio.Event()
    allow_write = asyncio.Event()

    async def slow_write(*args, **kwargs) -> None:
        write_started.set()
        await allow_write.wait()

    tracker.stats_manager.add_voice_intervals = AsyncMock(side_effect=slow_write)
    first_now = datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
    tracker._disconnected_at = None
    tracker.voice_sessions = {123: _VoiceSession(first_now - timedelta(minutes=2), 1)}
    tracker._pending_voice = {}

    with patch("cogs.user_stats.datetime") as mock_datetime:
        mock_datetime.now.return_value = first_now
        first_flush = asyncio.create_task(tracker._flush_active(restart=True))
        await write_started.wait()
        second_flush = asyncio.create_task(tracker._flush_active(restart=True))
        await asyncio.sleep(0)
        allow_write.set()
        await asyncio.gather(first_flush, second_flush)

    tracker.stats_manager.add_voice_intervals.assert_awaited_once_with(
        {(123, date(2026, 8, 20)): 120}
    )
    assert tracker.voice_sessions == {}


@pytest.mark.asyncio
async def test_daily_transfer_processes_stale_dates() -> None:
    """После простоя переносит в месяцы все старые дневные user-stats."""
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker._voice_lock = asyncio.Lock()
    tracker.voice_sessions = {}
    tracker._pending_voice = {}
    tracker.stats_manager = MagicMock()
    tracker.stats_manager.get_pending_daily_dates = AsyncMock(
        return_value=[date(2026, 8, 17), date(2026, 8, 18)]
    )
    tracker.stats_manager.transfer_daily_to_monthly = AsyncMock(return_value=True)

    with patch("cogs.user_stats.moscow_today", return_value=date(2026, 8, 20)):
        await UserStatsTracker.daily_transfer.coro(tracker)

    tracker.stats_manager.get_pending_daily_dates.assert_awaited_once_with(date(2026, 8, 20))
    transferred_dates = [
        call.args[0] for call in tracker.stats_manager.transfer_daily_to_monthly.await_args_list
    ]
    assert transferred_dates == [date(2026, 8, 17), date(2026, 8, 18), date(2026, 8, 19)]


@pytest.mark.asyncio
async def test_closed_voice_session_retries_fixed_duration_after_db_failure() -> None:
    """Сбой БД при выходе не начисляет время до следующего успешного сохранения."""
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker._pending_voice = {}
    tracker._voice_lock = asyncio.Lock()
    started = datetime(2026, 9, 20, 12, tzinfo=UTC)
    tracker._disconnected_at = None
    tracker.voice_sessions = {123: _VoiceSession(started, 1)}
    tracker.stats_manager = MagicMock()
    tracker.stats_manager.add_voice_intervals = AsyncMock(side_effect=[RuntimeError("DB"), None])

    with patch("cogs.user_stats.datetime") as clock:
        clock.now.return_value = started + timedelta(minutes=2)
        assert not await tracker._flush_active(restart=False)
    assert tracker.voice_sessions == {}
    assert tracker._pending_voice == {(123, date(2026, 9, 20)): 120}

    with patch("cogs.user_stats.datetime") as mock_datetime:
        mock_datetime.now.return_value = started + timedelta(minutes=7)
        assert await tracker._flush_active(restart=True)

    expected = {(123, date(2026, 9, 20)): 120}
    assert tracker.stats_manager.add_voice_intervals.await_args_list == [call(expected)] * 2
    assert tracker._pending_voice == {}


@pytest.mark.parametrize("batch_size", [1, 2])
async def test_midnight_retry_only_repeats_the_failed_batch(batch_size) -> None:
    """Полночь может попасть и внутрь одного пакета, и на границу двух."""
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker._pending_voice = {}
    tracker._voice_lock = asyncio.Lock()
    tracker._disconnected_at = None
    tracker.voice_sessions = {123: _VoiceSession(datetime(2026, 9, 20, 20, 59, 30, tzinfo=UTC), 1)}
    tracker.stats_manager = MagicMock()
    first = {(123, date(2026, 9, 20)): 30}
    second = {(123, date(2026, 9, 21)): 30}
    failed = second if batch_size == 1 else first | second
    tracker.stats_manager.add_voice_intervals = AsyncMock(
        side_effect=([None] if batch_size == 1 else []) + [RuntimeError("DB"), None]
    )

    with (
        patch("utils.activity.pending._BATCH_SIZE", batch_size),
        patch("cogs.user_stats.datetime") as clock,
    ):
        clock.now.return_value = datetime(2026, 9, 20, 21, 0, 30, tzinfo=UTC)
        assert not await tracker._flush_active(restart=False)
        assert tracker.voice_sessions == {}
        assert tracker._pending_voice == failed
        assert await tracker._flush_active(restart=True)
        assert await tracker._flush_active(restart=True)

    confirmed = [call(first)] if batch_size == 1 else []
    assert (
        tracker.stats_manager.add_voice_intervals.await_args_list == confirmed + [call(failed)] * 2
    )
    assert tracker._pending_voice == {}


@pytest.mark.asyncio
async def test_active_voice_retry_preserves_elapsed_time_once() -> None:
    """Неуспешный flush не повторяет уже поставленный в очередь отрезок."""
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker._pending_voice = {}
    tracker._voice_lock = asyncio.Lock()
    tracker.bot = MagicMock()
    tracker.bot.guilds = [MagicMock(unavailable=False)]
    started = datetime(2026, 9, 20, 12, tzinfo=UTC)
    tracker._disconnected_at = None
    tracker.voice_sessions = {123: _VoiceSession(started, 1)}
    tracker.stats_manager = MagicMock()
    tracker.stats_manager.add_voice_intervals = AsyncMock(side_effect=[RuntimeError("DB"), None])

    with (
        patch("cogs.user_stats.datetime") as mock_datetime,
        patch.object(tracker, "_active_channels", return_value={123: 1}),
    ):
        mock_datetime.now.return_value = started + timedelta(minutes=2)
        assert not await tracker._flush_active(restart=True)
        assert tracker.voice_sessions[123].cursor == started + timedelta(minutes=2)
        mock_datetime.now.return_value = started + timedelta(minutes=5)
        assert await tracker._flush_active(restart=True)

    assert tracker.stats_manager.add_voice_intervals.await_args_list == [
        call({(123, started.date()): 120}),
        call({(123, started.date()): 300}),
    ]
    assert tracker._pending_voice == {}


@pytest.mark.asyncio
async def test_daily_transfer_waits_for_pending_voice() -> None:
    """Дневные итоги не архивируются до успешного сохранения голосовой очереди."""
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker._pending_voice = {(123, date(2026, 9, 19)): 120}
    tracker._voice_lock = asyncio.Lock()
    tracker.voice_sessions = {}
    tracker.stats_manager = MagicMock()
    tracker.stats_manager.add_voice_intervals = AsyncMock(side_effect=RuntimeError("DB"))
    tracker.stats_manager.transfer_daily_to_monthly = AsyncMock()

    await UserStatsTracker.daily_transfer.coro(tracker)

    tracker.stats_manager.transfer_daily_to_monthly.assert_not_awaited()
    assert tracker._pending_voice == {(123, date(2026, 9, 19)): 120}


@pytest.mark.parametrize(
    ("scope", "month", "caption"),
    [("yearly", None, "🎉 Итоги года в PD Room"), ("monthly", 8, "🎉 Итоги месяца в PD Room")],
)
async def test_wrapped_post_uses_one_summary_and_link_button(
    tmp_path, scope, month, caption
) -> None:
    """Карточка и кнопка относятся к одному снимку; упоминания выключены."""
    from utils.wrapped.builder import ServerWrapped

    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker.bot = SimpleNamespace(user=SimpleNamespace(id=42))
    tracker.wrapped_delivery = WrappedDelivery(tmp_path / "wrapped.json")
    channel = MagicMock()
    channel.id = 123
    channel.send = AsyncMock(return_value=SimpleNamespace(id=456))
    tracker._report_channel = MagicMock(return_value=channel)
    summary = ServerWrapped(
        "Август 2026" if month else "2026 год",
        scope,
        10,
        60,
        3601,
        2,
        message_url="https://discord.com/channels/1/2/3",
    )
    tracker._server_summary = AsyncMock(return_value=summary)
    tracker._render_summary = AsyncMock(return_value=b"png")
    assert await tracker._post_server_wrapped(scope, 2025, month) == DeliveryResult.SENT
    tracker._server_summary.assert_awaited_once_with(scope, 2025, month)
    tracker._render_summary.assert_awaited_once_with(summary)
    sent = channel.send.await_args.kwargs
    assert sent["content"] == caption
    assert sent["view"].children[0].url == summary.message_url
    assert sent["allowed_mentions"].everyone is False
    assert sent["allowed_mentions"].users is False


@pytest.mark.asyncio
async def test_wrapped_read_failure_never_sends_zero_card(tmp_path) -> None:
    tracker = UserStatsTracker.__new__(UserStatsTracker)
    tracker.bot = SimpleNamespace(user=SimpleNamespace(id=42))
    tracker.wrapped_delivery = WrappedDelivery(tmp_path / "wrapped.json")
    channel = MagicMock()
    channel.send = AsyncMock()
    tracker._report_channel = MagicMock(return_value=channel)
    tracker._server_summary = AsyncMock(side_effect=RuntimeError("db"))
    assert await tracker._post_server_wrapped("monthly", 2026, 8) == DeliveryResult.DEFERRED
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_wrapped_summary_passes_public_channel_and_reaction_filters() -> None:
    from types import SimpleNamespace

    tracker = UserStatsTracker.__new__(UserStatsTracker)
    guild = MagicMock()
    guild.id = 1
    guild.members = [SimpleNamespace(id=8, bot=True), SimpleNamespace(id=9, bot=False)]
    tracker.bot = MagicMock()
    tracker.bot.guilds = [guild]
    tracker.reactions_manager = MagicMock()
    settings = SimpleNamespace(
        user_stats=SimpleNamespace(top_limit=5, data_since="2026-06-01"),
        top_reactions=SimpleNamespace(
            ignored_message_ids=[20],
            ignore_role_reaction_message=True,
            ignore_bots=True,
            ignore_self_reactions=True,
        ),
    )
    with (
        patch("cogs.user_stats.get_settings", return_value=settings),
        patch("cogs.user_stats.public_message_channel_ids", return_value={10}),
        patch(
            "cogs.user_stats.RoleReactionDataManager.get_message_info",
            AsyncMock(return_value=(10, 21)),
        ) as role_read,
        patch("cogs.user_stats.build_server_wrapped", autospec=True) as builder,
    ):
        await tracker._server_summary("monthly", 2026, 8)
    role_read.assert_awaited_once_with(1, strict=True)
    kwargs = builder.await_args.kwargs
    assert kwargs["allowed_channel_ids"] == {10}
    assert kwargs["excluded_message_ids"] == {20, 21}
    assert kwargs["excluded_user_ids"] == {8}
    assert kwargs["ignore_self_reactions"] is True


@pytest.mark.parametrize("scope,label", [("monthly", "Август 2026"), ("yearly", "2026 год")])
async def test_wrapped_fetches_unique_avatars_from_both_rankings_and_awards(scope, label):
    from utils.wrapped.builder import NamedValue, Nomination, ServerWrapped

    tracker = UserStatsTracker.__new__(UserStatsTracker)
    guild = MagicMock()
    tracker.bot = MagicMock()
    tracker.bot.guilds = [guild]
    tracker._fetch_avatars = AsyncMock(return_value={1: b"avatar"})
    summary = ServerWrapped(
        label,
        scope,
        1,
        1,
        1,
        3,
        top_messages=[NamedValue(1, 1)],
        top_voice=[NamedValue(2, 1)],
        nominations=[Nomination("", "Геймер", 3, "1 ч"), Nomination("", "По реакциям", 1, "1")],
    )
    with patch("cogs.user_stats.render_server_card", return_value=b"png") as render:
        assert await tracker._render_summary(summary) == b"png"
    tracker._fetch_avatars.assert_awaited_once_with([1, 2, 3], guild)
    assert render.call_args.args[2] == {1: b"avatar"}


_START = datetime(2026, 9, 20, 12, tzinfo=UTC)


@pytest.fixture
def voice_tracker():
    """Два участника в общем канале, без фоновых задач и настоящей БД."""
    channel = MagicMock(spec=discord.VoiceChannel, id=1)
    guild = MagicMock(spec=discord.Guild, afk_channel=None, unavailable=False)
    members = []
    for uid in (1, 2):
        member = MagicMock(spec=discord.Member, id=uid, bot=False, guild=guild, roles=[])
        member.voice = SimpleNamespace(
            channel=channel, self_deaf=False, deaf=False, self_mute=False, mute=False
        )
        members.append(member)
    channel.members = members.copy()
    guild.members = members
    bot = MagicMock(guilds=[guild])
    with patch("discord.ext.tasks.Loop.start"), patch("cogs.user_stats.datetime") as clock:
        clock.now.return_value = _START
        tracker = UserStatsTracker(bot)
        tracker.stats_manager.add_voice_intervals = AsyncMock()
        yield tracker, clock, members


def _seconds(tracker, uid: int) -> int:
    return sum(
        seconds
        for item in tracker.stats_manager.add_voice_intervals.await_args_list
        for (user_id, _), seconds in item.args[0].items()
        if user_id == uid
    )


@pytest.mark.parametrize(
    ("checkpoints", "end", "expected"),
    [
        ([50], 100, 100),
        ([20, 40], 59, 0),
        ([20, 40], 60, 60),
        ([300], 310, 310),
        ([60.9, 61.8, 63.7], 64.6, 64),
    ],
)
async def test_minimum_applies_to_the_whole_conversation(voice_tracker, checkpoints, end, expected):
    tracker, clock, members = voice_tracker
    await tracker.on_ready()
    for elapsed in checkpoints:
        clock.now.return_value = _START + timedelta(seconds=elapsed)
        assert await tracker._flush_active(restart=True)
    clock.now.return_value = _START + timedelta(seconds=end)
    before = members[0].voice
    before.channel.members.remove(members[0])
    members[0].voice = None
    await tracker.on_voice_state_update(members[0], before, SimpleNamespace(channel=None))
    assert not tracker.voice_sessions
    assert [_seconds(tracker, uid) for uid in (1, 2)] == [expected, expected]


async def test_short_midnight_prefix_is_counted_when_the_session_qualifies(voice_tracker):
    tracker, clock, _ = voice_tracker
    midnight = datetime(2026, 12, 31, 21, tzinfo=UTC)
    clock.now.return_value = midnight - timedelta(seconds=40)
    await tracker.on_ready()
    clock.now.return_value = midnight
    tracker.stats_manager.get_pending_daily_dates = AsyncMock(return_value=[])
    tracker.stats_manager.transfer_daily_to_monthly = AsyncMock(return_value=True)
    with patch("cogs.user_stats.moscow_today", return_value=date(2027, 1, 1)):
        await UserStatsTracker.daily_transfer.coro(tracker)
    tracker.stats_manager.add_voice_intervals.assert_not_awaited()
    clock.now.return_value = midnight + timedelta(seconds=20)
    assert await tracker._flush_active(restart=True)
    clock.now.return_value += timedelta(seconds=5)
    assert await tracker._flush_active(restart=False)
    assert tracker.stats_manager.add_voice_intervals.await_args_list == [
        call(
            {
                (1, date(2026, 12, 31)): 40,
                (1, date(2027, 1, 1)): 20,
                (2, date(2026, 12, 31)): 40,
                (2, date(2027, 1, 1)): 20,
            }
        ),
        call({(1, date(2027, 1, 1)): 5, (2, date(2027, 1, 1)): 5}),
    ]


async def test_move_rechecks_both_channels_without_splitting_active_member(voice_tracker):
    tracker, clock, (first, second) = voice_tracker
    third = MagicMock(spec=discord.Member, id=3, bot=False, guild=first.guild, roles=[])
    other = MagicMock(spec=discord.VoiceChannel, id=2, members=[third])
    third.voice = SimpleNamespace(**{**vars(first.voice), "channel": other})
    first.guild.members = [first, second, third]
    await tracker.on_ready()
    assert set(tracker.voice_sessions) == {1, 2}
    clock.now.return_value += timedelta(seconds=40)
    before = first.voice
    before.channel.members.remove(first)
    other.members.append(first)
    first.voice = SimpleNamespace(**{**vars(before), "channel": other})
    await tracker.on_voice_state_update(first, before, first.voice)
    assert set(tracker.voice_sessions) == {1, 3}
    assert tracker.voice_sessions[1].channel_id == 2
    assert tracker.voice_sessions[1].cursor == _START
    clock.now.return_value += timedelta(seconds=30)
    assert await tracker._flush_active(restart=False)
    assert [_seconds(tracker, uid) for uid in (1, 2, 3)] == [70, 0, 0]


@pytest.mark.parametrize("reason", ["deaf", "self_deaf", "afk", "mute", "self_mute"])
async def test_voice_pauses_for_ineligible_state(voice_tracker, reason):
    tracker, clock, (first, second) = voice_tracker
    await tracker.on_ready()
    clock.now.return_value += timedelta(seconds=75)
    before = first.voice
    first.voice = SimpleNamespace(**vars(before))
    if reason == "afk":
        first.guild.afk_channel = first.voice.channel
    else:
        setattr(first.voice, reason, True)
    await tracker.on_voice_state_update(first, before, first.voice)
    if reason in ("mute", "self_mute"):
        assert first.id in tracker.voice_sessions
        cfg = get_settings().model_copy(deep=True)
        cfg.user_stats.count_while_muted = False
        with patch("cogs.user_stats.get_settings", return_value=cfg):
            await tracker.on_voice_state_update(first, before, first.voice)
    assert first.id not in tracker.voice_sessions
    assert _seconds(tracker, 1) == 75
    assert (second.id in tracker.voice_sessions) == (reason != "afk")


async def test_new_ready_does_not_count_an_offline_gap(voice_tracker):
    tracker, clock, (first, second) = voice_tracker
    await tracker.on_ready()
    clock.now.return_value += timedelta(seconds=120)
    await tracker.on_disconnect()
    clock.now.return_value += timedelta(seconds=180)
    await tracker.on_disconnect()
    assert await tracker._flush_active(restart=True)
    assert _seconds(tracker, 1) == 120
    clock.now.return_value += timedelta(minutes=5)
    await tracker.on_ready()
    assert tracker.voice_sessions[1].cursor == clock.now.return_value
    clock.now.return_value += timedelta(seconds=90)
    await tracker._flush_active(restart=False)
    assert [_seconds(tracker, uid) for uid in (1, 2)] == [210, 210]


async def test_ready_rechecks_lost_sessions_without_restarting_current_ones(voice_tracker):
    tracker, clock, (first, second) = voice_tracker
    await tracker.on_ready()
    clock.now.return_value += timedelta(minutes=5)
    first.voice.self_deaf = True
    await tracker.on_ready()
    assert set(tracker.voice_sessions) == {second.id}
    assert tracker.voice_sessions[second.id].cursor == _START
    await tracker._flush_active(restart=False)
    assert _seconds(tracker, first.id) == 0
    assert _seconds(tracker, second.id) == 300


async def test_resume_preserves_only_sessions_confirmed_by_replay(voice_tracker):
    tracker, clock, (first, second) = voice_tracker
    await tracker.on_ready()
    clock.now.return_value += timedelta(seconds=300)
    await tracker._flush_active(restart=True)
    clock.now.return_value += timedelta(seconds=10)
    await tracker.on_disconnect()
    clock.now.return_value += timedelta(seconds=15)
    before = first.voice
    first.voice = SimpleNamespace(**{**vars(before), "self_deaf": True})
    await tracker.on_voice_state_update(first, before, first.voice)
    first.voice.self_deaf = False
    await tracker.on_voice_state_update(first, before, first.voice)
    assert set(tracker.voice_sessions) == {second.id}
    clock.now.return_value += timedelta(seconds=5)
    await tracker.on_resumed()
    assert tracker.voice_sessions[first.id].cursor == clock.now.return_value
    assert tracker.voice_sessions[second.id].qualified
    clock.now.return_value += timedelta(seconds=10)
    await tracker._flush_active(restart=False)
    assert _seconds(tracker, first.id) == 310
    assert _seconds(tracker, second.id) == 340


async def test_guild_outage_and_gateway_outage_can_overlap(voice_tracker):
    tracker, clock, (first, second) = voice_tracker
    guild = first.guild
    await tracker.on_guild_available(guild)
    assert not tracker.voice_sessions
    await tracker.on_ready()
    clock.now.return_value += timedelta(seconds=120)
    await tracker.on_disconnect()
    clock.now.return_value += timedelta(seconds=55)
    guild.unavailable = True
    await tracker.on_guild_unavailable(guild)
    assert not tracker.voice_sessions
    clock.now.return_value += timedelta(seconds=40)
    await tracker.on_resumed()
    assert not tracker.voice_sessions
    guild.unavailable = False
    clock.now.return_value += timedelta(seconds=30)
    await tracker.on_guild_available(guild)
    assert tracker.voice_sessions[first.id].cursor == clock.now.return_value
    clock.now.return_value += timedelta(seconds=60)
    await tracker._flush_active(restart=False)
    assert [_seconds(tracker, uid) for uid in (first.id, second.id)] == [180, 180]


async def test_member_removal_stops_both_sessions_if_no_voice_event_arrives(voice_tracker):
    tracker, clock, (first, second) = voice_tracker
    await tracker.on_ready()
    clock.now.return_value += timedelta(seconds=90)
    first.guild.members = [second]
    first.voice.channel.members = [second]
    await tracker.on_member_remove(first)
    assert not tracker.voice_sessions
    assert [_seconds(tracker, uid) for uid in (1, 2)] == [90, 90]


async def test_guild_recovery_cannot_overtake_a_queued_unavailable_event(voice_tracker):
    tracker, clock, (first, _) = voice_tracker
    await tracker.on_ready()
    clock.now.return_value += timedelta(seconds=60)
    async with tracker._voice_lock:
        down = asyncio.create_task(tracker.on_guild_unavailable(first.guild))
        await asyncio.sleep(0)
        clock.now.return_value += timedelta(seconds=30)
        up = asyncio.create_task(tracker.on_guild_available(first.guild))
        await asyncio.sleep(0)
    await asyncio.gather(down, up)
    assert _seconds(tracker, first.id) == 60
    assert tracker.voice_sessions[first.id].cursor == clock.now.return_value


async def test_cancelled_periodic_write_is_not_replayed_at_shutdown(voice_tracker):
    tracker, clock, _ = voice_tracker
    await tracker.on_ready()
    started = asyncio.Event()
    release = asyncio.Event()

    async def store(*args, **kwargs):
        started.set()
        await release.wait()

    tracker.stats_manager.add_voice_intervals.side_effect = store
    clock.now.return_value += timedelta(seconds=300)
    flush = asyncio.create_task(tracker._flush_active(restart=True))
    await started.wait()
    flush.cancel()
    await asyncio.sleep(0)
    clock.now.return_value += timedelta(seconds=10)
    final = asyncio.create_task(tracker._flush_active(restart=False))
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await flush
    assert await final
    assert tracker.stats_manager.add_voice_intervals.await_args_list == [
        call({(uid, _START.date()): 300 for uid in (1, 2)}),
        call({(uid, _START.date()): 10 for uid in (1, 2)}),
    ]
    assert [_seconds(tracker, uid) for uid in (1, 2)] == [310, 310]
    assert not tracker._pending_voice


async def test_deaf_member_removal_stops_remaining_listener(voice_tracker):
    tracker, clock, (first, second) = voice_tracker
    second.voice.self_deaf = True
    await tracker.on_ready()
    assert set(tracker.voice_sessions) == {first.id}

    clock.now.return_value += timedelta(seconds=90)
    first.guild.members = [first]
    first.voice.channel.members = [first]
    await tracker.on_member_remove(second)
    clock.now.return_value += timedelta(seconds=210)
    await tracker._flush_active(restart=True)

    assert not tracker.voice_sessions
    assert [_seconds(tracker, uid) for uid in (first.id, second.id)] == [90, 0]


async def test_resume_uses_snapshot_from_before_the_database_wait(voice_tracker):
    tracker, clock, (first, second) = voice_tracker
    await tracker.on_ready()
    clock.now.return_value += timedelta(seconds=100)
    await tracker.on_disconnect()
    clock.now.return_value += timedelta(seconds=80)
    async with tracker._voice_lock:
        resume = asyncio.create_task(tracker.on_resumed())
        await asyncio.sleep(0)
        clock.now.return_value += timedelta(seconds=1)
        before = first.voice
        before.channel.members.remove(first)
        first.voice = None
        leave = asyncio.create_task(
            tracker.on_voice_state_update(first, before, SimpleNamespace(channel=None))
        )
        await asyncio.sleep(0)
    await asyncio.gather(resume, leave)

    assert not tracker.voice_sessions
    assert [_seconds(tracker, uid) for uid in (first.id, second.id)] == [181, 181]


@pytest.mark.parametrize(
    ("flag", "count_while_muted", "expected"),
    [
        ("self_deaf", True, 180),
        ("deaf", True, 180),
        ("self_mute", False, 180),
        ("mute", False, 180),
        ("self_mute", True, 260),
    ],
)
async def test_replay_observes_pause_even_after_cached_state_changes(
    voice_tracker, flag, count_while_muted, expected
):
    tracker, clock, (first, second) = voice_tracker
    cfg = get_settings().model_copy(deep=True)
    cfg.user_stats.count_while_muted = count_while_muted
    with patch("cogs.user_stats.get_settings", return_value=cfg):
        await tracker.on_ready()
        clock.now.return_value += timedelta(seconds=100)
        await tracker.on_disconnect()
        clock.now.return_value += timedelta(seconds=80)
        # В discord.py оба callback могут получить один и тот же уже обновлённый after.
        original = SimpleNamespace(**vars(first.voice))
        paused = SimpleNamespace(**{**vars(first.voice), flag: True})
        await tracker.on_voice_state_update(first, original, first.voice)
        await tracker.on_voice_state_update(first, paused, first.voice)
        await tracker.on_resumed()
        clock.now.return_value += timedelta(seconds=80)
        await tracker._flush_active(restart=False)

    assert [_seconds(tracker, uid) for uid in (first.id, second.id)] == [expected, 260]
