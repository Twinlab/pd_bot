"""Агрегаты /penis, восстановление и ограниченный размер снимка."""

import asyncio
import json
from datetime import datetime
from unittest.mock import patch

from utils.penis_stats import PenisStats, Roll, group_winners
from utils.time_utils import MOSCOW_TZ


async def test_roundtrip_concurrency_and_separate_results(tmp_path):
    path = tmp_path / "stats.json"
    store = PenisStats(path)
    await asyncio.gather(*(store.record(1, {1: Roll(4)}) for _ in range(10)))
    store = PenisStats(path)
    await store.record(2, {1: Roll(30, "snake", "back")})
    await store.record(1, {1: Roll(21, "normal", "cheek")})
    for event in ("meter", "missing", "forced", "infinity"):
        await store.record(1, {1: Roll(None, event)})
    await store.record(2, {})
    doc = json.loads(path.read_text(encoding="utf-8"))
    a, b = doc["users"]["1"], doc["users"]["2"]
    assert doc["total_cm"] == 91 and doc["ping_calls"] == 1
    assert (a["self_calls"], a["received"], b["other_calls"], b["calls"]) == (15, 1, 1, 2)
    assert a["lengths"][4] == 10 and sum(a["lengths"]) == 12
    assert a["records"] == {"small": 10, "same": 10, "large": 2, "nuance": 2}
    assert a["max_jump"] == 26 and a["previous"] is None
    assert a["events"] == dict.fromkeys(
        ["snake", "back", "cheek", "meter", "missing", "forced", "infinity"], 1
    )


async def test_voice_does_not_change_personal_records(tmp_path):
    store = PenisStats(tmp_path / "stats.json")
    await store.record(
        1,
        {1: Roll(5), 2: Roll(28, nuance="cheek"), 3: Roll(5), 4: Roll(None, "forced")},
        group=True,
    )
    data = store._load()

    assert group_winners({1: Roll(4), 2: Roll(4), 3: Roll(9, nuance="back")}) == {1, 2}
    assert group_winners({1: Roll(None, "forced"), 2: Roll(3, nuance="cheek")}) == set()
    assert data.group_cm == 38 and data.total_cm == 0 and data.group_calls == 1
    assert [u.group_wins for u in data.users.values()] == [1, 0, 1, 0]
    assert all(sum(u.lengths) == 0 and u.group_rounds == 1 for u in data.users.values())


async def test_day_and_minute_boundaries(tmp_path):
    store = PenisStats(tmp_path / "stats.json")
    with patch("utils.penis_stats.datetime") as clock:
        for day in (1, 1, 1, 2):
            clock.now.return_value = datetime(2026, 12, day, 1, 5, tzinfo=MOSCOW_TZ)
            await store.record(1, {1: Roll(0)})
    row = store._load().users[1]
    assert (row.days, row.peak_minute, row.minute_calls) == (2, 3, 1)
    assert row.lengths[0] == 4


async def test_unreadable_file_is_not_overwritten(tmp_path):
    path = tmp_path / "stats.json"
    path.write_bytes(b"{broken")
    await PenisStats(path).record(1, {1: Roll(15)})
    assert path.read_bytes() == b"{broken"


async def test_failed_write_is_retried_with_next_roll(tmp_path):
    store = PenisStats(tmp_path / "stats.json")
    await store.record(1, {1: Roll(1)})
    with patch("utils.penis_stats.save_snapshot", side_effect=OSError):
        await store.record(1, {1: Roll(2)})
    assert store._load().total_cm == 1
    await store.record(1, {1: Roll(3)})
    assert store._load().total_cm == 6


async def test_space_depends_on_players_not_number_of_rolls(tmp_path):
    store = PenisStats(tmp_path / "stats.json")
    await store.record(1, {1: Roll(4)})
    initial = store.path.stat().st_size
    assert b"\n" not in store.path.read_bytes()
    with patch("utils.penis_stats.save_snapshot"):
        for i in range(500):
            await store.record(1, {1: Roll(i % 31)})
    await store.record(1, {1: Roll(4)})
    assert store._load().users[1].calls == 502
    assert store.path.stat().st_size < initial + 128
