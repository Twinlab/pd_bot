"""Проверки очереди интервалов при сбоях и одновременной остановке."""

import asyncio
from datetime import date
from unittest.mock import AsyncMock, call, patch

import pytest
from tortoise.exceptions import IntegrityError

from utils.activity.pending import flush_pending
from utils.activity_data_manager import ActivityDataManager
from utils.user_stats_data_manager import UserStatsDataManager


async def test_failure_retains_the_failed_and_unstarted_writes(monkeypatch) -> None:
    monkeypatch.setattr("utils.activity.pending._BATCH_SIZE", 2)
    pending = {1: 120, 2: 90, 3: 30, 4: 5, 5: 8}
    save = AsyncMock(side_effect=[None, RuntimeError("SQLite"), None, None])
    with pytest.raises(RuntimeError, match="SQLite"):
        await flush_pending(pending, save)
    assert pending == {3: 30, 4: 5, 5: 8}
    await flush_pending(pending, save)
    assert pending == {}
    assert save.await_args_list == [
        call({1: 120, 2: 90}),
        call({3: 30, 4: 5}),
        call({3: 30, 4: 5}),
        call({5: 8}),
    ]


@pytest.mark.parametrize("fail", [False, True])
async def test_cancel_during_save_preserves_the_actual_result(fail: bool) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    pending = {1: 60, 2: 7}

    async def save(batch: dict[int, int]) -> None:
        assert batch == {1: 60, 2: 7}
        started.set()
        await release.wait()
        if fail:
            raise RuntimeError("SQLite")

    task = asyncio.create_task(flush_pending(pending, save))
    await started.wait()
    for _ in range(2):
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pending == ({1: 60, 2: 7} if fail else {})


async def test_cancelled_write_is_not_lost() -> None:
    pending = {1: 90}
    with pytest.raises(asyncio.CancelledError):
        await flush_pending(pending, AsyncMock(side_effect=asyncio.CancelledError))
    assert pending == {1: 90}


async def test_one_statement_per_tracker_keeps_dates_and_message_counts(stats_db) -> None:
    games = ActivityDataManager()
    stats = UserStatsDataManager()
    dec = date(2026, 12, 31)
    jan = date(2027, 1, 1)
    await stats.add_message(1, target_date=dec)
    await games.update_activity(1, "Dota 2", 5, target_date=dec)
    game_rows = {(uid, "Dota 2", dec): 300 for uid in range(1, 13)}
    game_rows[1, "CS2", jan] = 15
    voice_rows = {(uid, dec): 300 for uid in range(1, 8)}
    voice_rows[1, jan] = 10

    with patch.object(stats_db, "execute_query", wraps=stats_db.execute_query) as sql:
        await flush_pending(game_rows, games.add_game_intervals)
        await flush_pending(voice_rows, stats.add_voice_intervals)
        assert sql.await_count == 2

    assert not game_rows and not voice_rows
    assert (await games.get_daily_stats(dec))[1] == {"Dota 2": 305}
    assert await games.get_daily_stats(jan) == {1: {"CS2": 15}}
    december = await stats.get_profile_totals(year=2026)
    assert december[1].messages == 1
    assert sum(t.voice_seconds for t in december.values()) == 2100
    assert (await stats.get_profile_totals(year=2027))[1].voice_seconds == 10


@pytest.mark.parametrize("kind", ["games", "voice"])
async def test_partial_sql_failure_retries_without_doubling_first_row(stats_db, kind) -> None:
    day = date(2026, 11, 30)
    if kind == "games":
        table = "daily_activity"
        column = "seconds_played_today"
        write = ActivityDataManager().add_game_intervals
        queue = {(1, "A", day): 60, (2, "B", day): 80}
    else:
        table = "daily_user_stats"
        column = "voice_seconds"
        write = UserStatsDataManager().add_voice_intervals
        queue = {(1, day): 60, (2, day): 80}

    await stats_db.execute_script(
        f'''CREATE TEMP TRIGGER fail_second BEFORE INSERT ON {table}
            WHEN NEW.discord_user_id = 2 BEGIN SELECT RAISE(ABORT, 'busy'); END;'''
    )
    with pytest.raises(IntegrityError):
        await flush_pending(queue, write)
    assert len(queue) == 2
    assert not (await stats_db.execute_query(f"SELECT * FROM {table}"))[1]

    await stats_db.execute_script("DROP TRIGGER fail_second")
    await flush_pending(queue, write)
    await flush_pending(queue, write)
    assert not queue
    _, rows = await stats_db.execute_query(f"SELECT {column} FROM {table} ORDER BY discord_user_id")
    assert [row[0] for row in rows] == [60, 80]


async def test_large_backlog_splits_into_bounded_statements(stats_db) -> None:
    manager = UserStatsDataManager()
    rows = {(uid, date(2026, 12, 1)): uid for uid in range(1, 301)}
    with patch.object(stats_db, "execute_query", wraps=stats_db.execute_query) as sql:
        await flush_pending(rows, manager.add_voice_intervals)
        assert [len(c.args[1]) for c in sql.await_args_list] == [512, 512, 176]
    assert not rows
    totals = await manager.get_profile_totals(year=2026)
    assert all(totals[uid].voice_seconds == uid for uid in range(1, 301))
