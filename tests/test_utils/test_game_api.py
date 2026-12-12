"""Общие проверки HTTP-сессий, кэша и повторов игровых запросов."""

import asyncio
import gc
import logging
import weakref
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from utils.game_api import (
    GameApiClient,
    NonRetryable,
    RateLimited,
    SharedRequests,
    get_cached_response,
    parse_retry_after,
    prune_expired_cache,
    save_to_cache,
)


@pytest.fixture
def client() -> GameApiClient:
    return GameApiClient(logging.getLogger("test.game_api"))


@pytest.mark.parametrize(
    ("header", "seconds"), [(None, 5), ("soon", 5), ("12", 12), ("9999", 60), ("-5", 0)]
)
def test_retry_after_is_bounded(header, seconds):
    assert parse_retry_after(header) == seconds


async def test_concurrent_requests_share_one_session_per_service(client):
    other = GameApiClient(logging.getLogger("test.other"))
    with patch("utils.game_api.aiohttp.ClientSession") as factory:
        factory.side_effect = [MagicMock(closed=False), MagicMock(closed=False)]
        a, b, c = await asyncio.gather(
            client.get_session(), client.get_session(), other.get_session()
        )
    assert a is b
    assert a is not c
    assert factory.call_count == 2


async def test_close_releases_session_and_is_idempotent(client):
    session = MagicMock(closed=False, close=AsyncMock())
    replacement = MagicMock(closed=False)
    with patch("utils.game_api.aiohttp.ClientSession", side_effect=[session, replacement]):
        assert await client.get_session() is session
        await client.close()
        await client.close()
        assert await client.get_session() is replacement
    session.close.assert_awaited_once()


async def test_same_key_waits_for_the_first_result(client):
    stored = {}
    calls = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def read(key):
        return stored.get(key)

    async def request():
        calls.append("fetch")
        started.set()
        await release.wait()
        stored["match"] = {"id": 1}
        return stored["match"]

    with patch("utils.game_api.get_cached_response", read):
        first = asyncio.create_task(client.cached("match", request))
        await started.wait()
        second = asyncio.create_task(client.cached("match", request))
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.gather(first, second) == [{"id": 1}, {"id": 1}]

    assert calls == ["fetch"]
    gc.collect()
    assert "match" not in client._locks


async def test_failed_attempt_releases_partial_data_without_collect():
    class Payload:
        pass

    partial = None

    async def download():
        nonlocal partial
        buffer = Payload()
        partial = weakref.ref(buffer)
        raise TimeoutError()

    requests = SharedRequests[bytes]()
    try:
        await requests.run("image", download)
    except TimeoutError:
        pass
    assert partial is not None and partial() is None


async def test_cold_key_uses_one_read(client):
    with patch("utils.game_api.get_cached_response", return_value=None) as read:
        result = await client.cached("match", AsyncMock(return_value={"id": 2}))
    read.assert_awaited_once_with("match")
    assert result == {"id": 2}


async def test_cancelled_owner_releases_key_for_next_request(client):
    started = asyncio.Event()

    async def slow():
        started.set()
        await asyncio.Event().wait()

    with patch("utils.game_api.get_cached_response", return_value=None):
        first = asyncio.create_task(client.cached("match", slow))
        await asyncio.wait_for(started.wait(), timeout=2)
        next_request = AsyncMock(return_value={"id": 2})
        second = asyncio.create_task(client.cached("match", next_request))
        await asyncio.sleep(0)
        next_request.assert_not_awaited()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert await asyncio.wait_for(second, timeout=2) == {"id": 2}


@pytest.mark.parametrize("share_attempt", [False, True])
async def test_waiter_does_not_reopen_session_after_close(client, share_attempt):
    started = asyncio.Event()
    release = asyncio.Event()

    async def request():
        await client.get_session()
        started.set()
        await release.wait()
        return None

    with (
        patch("utils.game_api.get_cached_response", return_value=None),
        patch("utils.game_api.aiohttp.ClientSession") as factory,
    ):
        factory.return_value = MagicMock(closed=False, close=AsyncMock())
        first = asyncio.create_task(client.cached("item", request, share_attempt=share_attempt))
        await asyncio.wait_for(started.wait(), timeout=2)
        second = asyncio.create_task(client.cached("item", request, share_attempt=share_attempt))
        await asyncio.sleep(0)
        await client.close()
        if share_attempt:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            release.set()
            assert await first is None
        assert await asyncio.wait_for(second, timeout=2) is None
        factory.assert_called_once()
        factory.return_value.close.assert_awaited_once()
        assert client._session is None


async def test_no_cache_key_skips_sqlite(client):
    with patch("utils.game_api.get_cached_response") as read:
        result = await client.cached(None, AsyncMock(return_value={"id": 2}))
    read.assert_not_awaited()
    assert result == {"id": 2}


async def test_unavailable_response_does_not_block_the_next_request(client):
    with patch("utils.game_api.get_cached_response", return_value=None):
        request = AsyncMock(side_effect=[None, {"ok": True}])
        assert await client.cached("player", request) is None
        assert await client.cached("player", request) == {"ok": True}


async def test_backoff_and_retry_after_are_independent(client):
    request = AsyncMock(side_effect=[None, RateLimited("Test", 4), None, {"ok": True}])
    with patch("utils.game_api.asyncio.sleep") as sleep:
        assert await client.with_retry(request, 4) == {"ok": True}
    assert sleep.await_args_list == [call(1), call(4), call(2)]


async def test_permanent_error_stops_retries(client):
    request = AsyncMock(side_effect=NonRetryable("invalid"))
    assert await client.with_retry(request, 3) is None
    request.assert_awaited_once()


async def test_prune_removes_only_expired_cache_entries():
    cache = MagicMock()
    cache.all.return_value.only = AsyncMock(
        return_value=[
            MagicMock(key="old", timestamp=100, ttl=20),
            MagicMock(key="new", timestamp=101, ttl=20),
        ]
    )
    cache.filter.return_value.delete = AsyncMock(return_value=1)
    with (
        patch("utils.game_api.APICache", cache),
        patch("utils.game_api.time.time", return_value=120),
    ):
        assert await prune_expired_cache() == 1
    cache.filter.assert_called_once_with(key__in=["old"])


async def test_get_cached_response_found():
    """Тест получения данных из кэша (найдено)."""
    mock_entry = MagicMock()
    mock_entry.data = {"test": "data"}
    mock_entry.timestamp = 1000000000
    mock_entry.ttl = 300

    with (
        patch("utils.models.APICache.get_or_none", new_callable=AsyncMock) as mock_get,
        patch("time.time", return_value=1000000000),
    ):
        mock_get.return_value = mock_entry
        result = await get_cached_response("test_key")
        assert result == {"test": "data"}


async def test_get_cached_response_expired():
    """Тест получения данных из кэша (истек срок действия)."""
    mock_entry = MagicMock()
    mock_entry.timestamp = 1000
    mock_entry.ttl = 300
    mock_entry.delete = AsyncMock()

    with (
        patch("utils.models.APICache.get_or_none", new_callable=AsyncMock) as mock_get,
        patch("time.time", return_value=2000),
    ):
        mock_get.return_value = mock_entry
        result = await get_cached_response("test_key")
        assert result is None
        mock_entry.delete.assert_called_once()


async def test_save_to_cache():
    """Тест сохранения данных в кэш."""
    with patch("utils.models.APICache.update_or_create", new_callable=AsyncMock) as mock_update:
        await save_to_cache("test_key", {"data": 1})
        mock_update.assert_called_once()
