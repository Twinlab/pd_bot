"""Регрессии загрузки и ограниченного кэша картинок карточек."""

import asyncio
import gc
from collections import OrderedDict
from unittest.mock import AsyncMock, MagicMock

import pytest

from utils.match_card import images


def _response(data: bytes = b"image", *, status: int = 200) -> MagicMock:
    async def chunks():
        yield data

    response = MagicMock(status=status)
    response.content.iter_chunked.return_value = chunks()
    request = MagicMock()
    request.__aenter__ = AsyncMock(return_value=response)
    request.__aexit__ = AsyncMock(return_value=False)
    return request


@pytest.fixture
def session(monkeypatch):
    session = MagicMock()
    monkeypatch.setattr(images, "_cache", OrderedDict())
    monkeypatch.setattr(images, "_get_session", AsyncMock(return_value=session))
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["http", "timeout", "empty", "oversize"])
async def test_failed_download_recovers_without_restart(session, monkeypatch, failure):
    """Временная ошибка не закрепляет заглушку за URL до рестарта."""
    monkeypatch.setattr(images, "_MAX_BYTES", 5)
    failed = (
        _response(b"image", status=503)
        if failure == "http"
        else _response(b"" if failure == "empty" else b"too-large")
    )
    if failure == "timeout":
        failed.__aenter__.side_effect = TimeoutError()
    session.get.side_effect = [failed, _response()]

    assert await images.fetch_image_bytes("https://example.test/avatar") is None
    assert await images.fetch_image_bytes("https://example.test/avatar") == b"image"
    assert session.get.call_count == 2
    assert await images.fetch_image_bytes("https://example.test/avatar") == b"image"
    assert session.get.call_count == 2


@pytest.mark.asyncio
async def test_cache_evicts_least_recently_used_image(session, monkeypatch):
    """Часто используемая картинка переживает вытеснение старого URL."""
    monkeypatch.setattr(images, "_CACHE_MAX_ENTRIES", 2)
    session.get.side_effect = [_response(b"a"), _response(b"b"), _response(b"c")]
    await images.fetch_image_bytes("a")
    await images.fetch_image_bytes("b")
    assert await images.fetch_image_bytes("a") == b"a"
    await images.fetch_image_bytes("c")
    assert list(images._cache) == ["a", "c"]


@pytest.mark.asyncio
async def test_cache_respects_total_byte_budget(session, monkeypatch):
    """Большие картинки ограничены общим бюджетом, а не только числом URL."""
    monkeypatch.setattr(images, "_CACHE_MAX_BYTES", 5)
    session.get.side_effect = [_response(b"aaa"), _response(b"bbb")]
    await images.fetch_image_bytes("a")
    await images.fetch_image_bytes("b")
    assert dict(images._cache) == {"b": b"bbb"}


@pytest.mark.asyncio
async def test_oversized_response_stops_reading_early(session, monkeypatch):
    """Предел проверяется во время чтения, без загрузки остального тела."""
    monkeypatch.setattr(images, "_MAX_BYTES", 4)
    consumed = []

    async def chunks():
        for chunk in (b"abc", b"de", b"unread"):
            consumed.append(chunk)
            yield chunk

    request = _response()
    request.__aenter__.return_value.content.iter_chunked.return_value = chunks()
    session.get.return_value = request

    assert await images.fetch_image_bytes("large") is None
    assert consumed == [b"abc", b"de"]
    assert "large" not in images._cache


async def test_parallel_downloads_share_only_matching_url(session):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow():
        started.set()
        await release.wait()
        yield b"shared"

    request = _response()
    request.__aenter__.return_value.content.iter_chunked.return_value = slow()
    session.get.side_effect = lambda url: request if url == "a" else _response(b"other")
    tasks = [asyncio.create_task(images.fetch_image_bytes("a")) for _ in range(8)]
    await asyncio.wait_for(started.wait(), timeout=2)
    assert await asyncio.wait_for(images.fetch_image_bytes("b"), timeout=2) == b"other"
    release.set()
    results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
    assert session.get.call_count == 2
    assert results == [b"shared"] * 8
    assert all(value is results[0] for value in results)
    gc.collect()
    assert "a" not in images._downloads._active


@pytest.mark.parametrize("cancel_owner", [True, False])
async def test_cancelled_download_leaves_other_caller_working(session, cancel_owner):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow():
        started.set()
        await release.wait()
        yield b"ready"

    request = _response()
    request.__aenter__.return_value.content.iter_chunked.return_value = slow()
    session.get.side_effect = [request, _response(b"ready")]
    first = asyncio.create_task(images.fetch_image_bytes("a"))
    await asyncio.wait_for(started.wait(), timeout=2)
    second = asyncio.create_task(images.fetch_image_bytes("a"))
    await asyncio.sleep(0)
    assert session.get.call_count == 1
    cancelled, survivor = (first, second) if cancel_owner else (second, first)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    release.set()
    assert await asyncio.wait_for(survivor, timeout=2) == b"ready"
    assert session.get.call_count == 1 + int(cancel_owner)
    request.__aexit__.assert_awaited_once()


async def test_shutdown_does_not_open_a_new_session_for_a_waiter(monkeypatch):
    started = asyncio.Event()
    closing = asyncio.Event()

    async def slow():
        started.set()
        await closing.wait()
        raise ConnectionError("closed")

    request = _response()
    request.__aenter__.side_effect = slow
    connection = MagicMock(closed=False)
    connection.get.side_effect = [request, RuntimeError("session closed")]

    async def close():
        connection.closed = True
        closing.set()

    connection.close = AsyncMock(side_effect=close)
    monkeypatch.setattr(images, "_session", connection)
    monkeypatch.setattr(images, "_cache", OrderedDict())
    factory = MagicMock(side_effect=AssertionError("unexpected reopen"))
    monkeypatch.setattr(images.aiohttp, "ClientSession", factory)
    first = asyncio.create_task(images.fetch_image_bytes("a"))
    await asyncio.wait_for(started.wait(), timeout=2)
    second = asyncio.create_task(images.fetch_image_bytes("a"))
    await asyncio.sleep(0)
    await images.close_session()
    assert await asyncio.wait_for(asyncio.gather(first, second), timeout=2) == [None, None]
    factory.assert_not_called()
    connection.close.assert_awaited_once()


async def test_simultaneous_timeout_is_shared_but_next_call_retries(session):
    async def timeout():
        await asyncio.sleep(0)
        raise TimeoutError()

    request = _response()
    request.__aenter__.side_effect = timeout
    session.get.side_effect = [request, _response(b"back")]
    results = await asyncio.gather(*(images.fetch_image_bytes("a") for _ in range(8)))
    assert results == [None] * 8
    session.get.assert_called_once_with("a")
    assert await images.fetch_image_bytes("a") == b"back"
    assert session.get.call_count == 2
