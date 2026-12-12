"""Тесты для модуля dota_api."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import utils.dota_api as dota_api_module
from utils.dota_api import (
    StratzNonRetryable,
    StratzRateLimited,
    close_session,
    fetch_items_data,
    query_api,
    query_api_with_retry,
)
from utils.game_api import GameApiClient
from utils.models import APICache


class TestDotaAPI:
    """Тесты для функций взаимодействия с API Dota 2."""

    @pytest.fixture(autouse=True)
    def isolated_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dota_api_module, "_client", GameApiClient(dota_api_module.logger))

    @pytest.mark.asyncio
    async def test_query_api_success(self):
        """Тест успешного запроса к API."""
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.json.return_value = {"data": {"hero": "Pudge"}}

        mock_session = MagicMock()
        mock_session.closed = False

        # post возвращает контекстный менеджер
        mock_post_cm = MagicMock()
        mock_post_cm.__aenter__.return_value = mock_response
        mock_post_cm.__aexit__.return_value = None

        mock_session.post.return_value = mock_post_cm

        with patch("utils.game_api.aiohttp.ClientSession", return_value=mock_session):
            result = await query_api("query", "url", {})
            assert result == {"hero": "Pudge"}

    @pytest.mark.asyncio
    async def test_query_api_uses_empty_cached_response(self):
        """Пустой валидный JSON остаётся cache hit, а не вызывает повторный HTTP-запрос."""
        with (
            patch(
                "utils.game_api.get_cached_response",
                new=AsyncMock(return_value={}),
            ),
            patch("utils.dota_api._do_query_api", new=AsyncMock()) as mock_query,
        ):
            result = await query_api("query", "url", {}, cache_key="empty")

        assert result == {}
        mock_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_query_api_reuses_session(self):
        """Тест переиспользования сессии между запросами."""
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.json.return_value = {"data": {"hero": "Pudge"}}

        mock_session = MagicMock()
        mock_session.closed = False

        mock_post_cm = MagicMock()
        mock_post_cm.__aenter__.return_value = mock_response
        mock_post_cm.__aexit__.return_value = None

        mock_session.post.return_value = mock_post_cm

        with patch("utils.game_api.aiohttp.ClientSession", return_value=mock_session) as mock_cls:
            await query_api("query1", "url", {})
            await query_api("query2", "url", {})
            # Сессия создаётся только один раз
            mock_cls.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_session(self):
        """Тест закрытия модульной сессии."""
        mock_session = MagicMock()
        mock_session.closed = False
        mock_session.close = AsyncMock()
        dota_api_module._client._session = mock_session

        await close_session()

        mock_session.close.assert_called_once()
        assert dota_api_module._client._session is None

    @pytest.mark.asyncio
    async def test_close_session_already_closed(self):
        """Тест закрытия уже закрытой сессии."""
        mock_session = MagicMock()
        mock_session.closed = True
        dota_api_module._client._session = mock_session

        await close_session()

        assert dota_api_module._client._session is None

    @pytest.mark.asyncio
    async def test_query_api_with_retry_success(self):
        """Тест успешного запроса с повторными попытками."""
        with (
            patch("utils.dota_api.query_api", new_callable=AsyncMock) as mock_query,
            patch("utils.game_api.asyncio.sleep"),
        ):
            mock_query.side_effect = [None, {"data": "success"}]
            result = await query_api_with_retry("query", "url", {})
            assert result == {"data": "success"}
            assert mock_query.call_count == 2

    @pytest.mark.asyncio
    async def test_fetch_items_data_cached(self):
        """Тест получения предметов из кэша."""
        cached_data = {"1": {"name": "blink"}}
        with patch("utils.game_api.get_cached_response", new_callable=AsyncMock) as mock_get_cache:
            mock_get_cache.return_value = cached_data
            result = await fetch_items_data("url", {})
            assert result == {1: {"name": "blink"}}

    async def test_simultaneous_cards_fetch_items_once(self, stats_db):
        started = asyncio.Event()
        release = asyncio.Event()

        async def query(*args):
            started.set()
            await release.wait()
            return {"constants": {"items": [{"id": 1, "name": "item_blink"}]}}

        with patch("utils.dota_api.query_api", side_effect=query) as request:
            tasks = [asyncio.create_task(fetch_items_data("url", {})) for _ in range(8)]
            await asyncio.wait_for(started.wait(), timeout=2)
            release.set()
            data = await asyncio.wait_for(asyncio.gather(*tasks), timeout=3)
        request.assert_awaited_once()
        expected = {1: {"name": "item_blink", "displayName": "", "image": ""}}
        assert data == [expected] * 8
        data[0][1]["name"] = "changed"
        assert data[1] == expected
        entry = await APICache.get(key="dota_items")
        assert entry.data == {"1": expected[1]}
        assert entry.ttl == 3000

    async def test_parallel_items_rate_limit_is_shared_and_retried_later(self, stats_db):
        valid = {"constants": {"items": [{"id": 2, "name": "item_boots"}]}}
        with patch("utils.dota_api.query_api", side_effect=[StratzRateLimited(5), valid]) as query:
            results = await asyncio.gather(
                *(fetch_items_data("url", {}) for _ in range(8)), return_exceptions=True
            )
            assert all(isinstance(exc, StratzRateLimited) for exc in results)
            query.assert_awaited_once()
            assert (await fetch_items_data("url", {}))[2]["name"] == "item_boots"
        assert query.await_count == 2

    @pytest.mark.parametrize("failure", [None, {"invalid": True}])
    async def test_item_failure_is_not_cached(self, stats_db, failure):
        valid = {"constants": {"items": [{"id": 2, "name": "item_boots"}]}}
        with patch("utils.dota_api.query_api", side_effect=[failure, valid]) as request:
            assert await fetch_items_data("url", {}) == {}
            assert not await APICache.exists(key="dota_items")
            assert (await fetch_items_data("url", {}))[2]["name"] == "item_boots"
        assert request.await_count == 2

    @pytest.mark.asyncio
    async def test_query_api_raises_rate_limited(self):
        """Тест: 429 пробрасывается как StratzRateLimited с Retry-After."""
        mock_response = AsyncMock()
        mock_response.status = 429
        mock_response.headers = {"Retry-After": "7"}
        mock_response.text.return_value = "Too Many Requests"

        mock_session = MagicMock()
        mock_session.closed = False
        mock_post_cm = MagicMock()
        mock_post_cm.__aenter__.return_value = mock_response
        mock_post_cm.__aexit__.return_value = None
        mock_session.post.return_value = mock_post_cm

        with patch("utils.game_api.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(StratzRateLimited) as exc_info:
                await query_api("query", "url", {})
            assert exc_info.value.retry_after == 7.0

    @pytest.mark.asyncio
    async def test_query_api_raises_non_retryable_on_4xx(self):
        """Тест: 4xx (например, 401) сразу даёт StratzNonRetryable."""
        mock_response = AsyncMock()
        mock_response.status = 401
        mock_response.headers = {}
        mock_response.text.return_value = "Unauthorized"

        mock_session = MagicMock()
        mock_session.closed = False
        mock_post_cm = MagicMock()
        mock_post_cm.__aenter__.return_value = mock_response
        mock_post_cm.__aexit__.return_value = None
        mock_session.post.return_value = mock_post_cm

        with patch("utils.game_api.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(StratzNonRetryable):
                await query_api("query", "url", {})

    @pytest.mark.asyncio
    async def test_query_api_raises_non_retryable_on_graphql_errors(self):
        """Тест: GraphQL errors → StratzNonRetryable, не транзиентная ошибка."""
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.headers = {}
        mock_response.json.return_value = {"errors": [{"message": "bad query"}]}

        mock_session = MagicMock()
        mock_session.closed = False
        mock_post_cm = MagicMock()
        mock_post_cm.__aenter__.return_value = mock_response
        mock_post_cm.__aexit__.return_value = None
        mock_session.post.return_value = mock_post_cm

        with patch("utils.game_api.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(StratzNonRetryable):
                await query_api("query", "url", {})

    @pytest.mark.asyncio
    async def test_query_api_returns_none_on_5xx(self):
        """Тест: 5xx — transient, возвращаем None для retry-обёртки."""
        mock_response = AsyncMock()
        mock_response.status = 503
        mock_response.headers = {}
        mock_response.text.return_value = "Service Unavailable"

        mock_session = MagicMock()
        mock_session.closed = False
        mock_post_cm = MagicMock()
        mock_post_cm.__aenter__.return_value = mock_response
        mock_post_cm.__aexit__.return_value = None
        mock_session.post.return_value = mock_post_cm

        with patch("utils.game_api.aiohttp.ClientSession", return_value=mock_session):
            result = await query_api("query", "url", {})
            assert result is None

    @pytest.mark.asyncio
    async def test_query_api_with_retry_handles_rate_limit(self):
        """Тест: при 429 ретрай-обёртка ждёт Retry-After и повторяет запрос."""
        with (
            patch("utils.dota_api.query_api", new_callable=AsyncMock) as mock_query,
            patch("utils.game_api.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_query.side_effect = [
                StratzRateLimited(2.0),
                {"hero": "Pudge"},
            ]
            result = await query_api_with_retry("q", "url", {})
            assert result == {"hero": "Pudge"}
            assert mock_query.call_count == 2
            mock_sleep.assert_any_await(2.0)

    @pytest.mark.asyncio
    async def test_query_api_with_retry_short_circuits_non_retryable(self):
        """Тест: на StratzNonRetryable сразу None, без повторных попыток."""
        with patch("utils.dota_api.query_api", new_callable=AsyncMock) as mock_query:
            mock_query.side_effect = StratzNonRetryable("bad")
            result = await query_api_with_retry("q", "url", {}, max_retries=5)
            assert result is None
            assert mock_query.call_count == 1
