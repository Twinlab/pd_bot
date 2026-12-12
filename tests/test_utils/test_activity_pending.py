"""Проверки очереди интервалов при сбоях и одновременной остановке."""

import asyncio
from unittest.mock import AsyncMock, call

import pytest

from utils.activity.pending import flush_pending


async def test_failure_retains_the_failed_and_unstarted_writes() -> None:
    pending = {1: 120, 2: 90, 3: 30}
    save = AsyncMock(side_effect=[None, RuntimeError("SQLite"), None, None])
    with pytest.raises(RuntimeError, match="SQLite"):
        await flush_pending(pending, save)
    assert pending == {2: 90, 3: 30}
    await flush_pending(pending, save)
    assert pending == {}
    assert save.await_args_list == [call(1, 120), call(2, 90), call(2, 90), call(3, 30)]


@pytest.mark.parametrize("fail", [False, True])
async def test_cancel_during_save_preserves_the_actual_result(fail: bool) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    pending = {1: 60, 2: 7}

    async def save(key: int, seconds: int) -> None:
        assert (key, seconds) == (1, 60)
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
    assert pending == ({1: 60, 2: 7} if fail else {2: 7})


async def test_cancelled_write_is_not_lost() -> None:
    pending = {1: 90}
    with pytest.raises(asyncio.CancelledError):
        await flush_pending(pending, AsyncMock(side_effect=asyncio.CancelledError))
    assert pending == {1: 90}
