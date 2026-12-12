"""Клиент FACEIT Data API для статистики CS2."""

import logging
from typing import Any, cast

import aiohttp

from utils.game_api import (
    GameApiClient,
    NonRetryable,
    RateLimited,
    parse_retry_after,
    save_to_cache,
)

BASE_URL = "https://open.faceit.com/data/v4"

logger = logging.getLogger("bot.utils.cs_api")
_client = GameApiClient(logger)


class FaceitRateLimited(RateLimited):
    """Превышен лимит запросов FACEIT."""

    def __init__(self, retry_after: float) -> None:
        super().__init__("FACEIT", retry_after)


class FaceitNonRetryable(NonRetryable):
    """Невозвратная ошибка FACEIT API: 4xx (кроме 429 и 404)."""


class FaceitNotFound(NonRetryable):
    """Ресурс не найден (404): игрок/матч не существует или нет CS2-данных."""


async def close_session() -> None:
    """Закрывает сессию FACEIT при остановке бота."""
    await _client.close()


async def faceit_get(
    path: str,
    api_key: str,
    params: dict[str, Any] | None = None,
    cache_key: str | None = None,
    ttl: int = 300,
) -> dict[str, Any] | None:
    """Запрашивает данные FACEIT, объединяя обращения с одним ключом кэша.

    Returns:
        Данные ответа или None при временной ошибке.

    Raises:
        FaceitRateLimited: Превышен лимит запросов (429).
        FaceitNotFound: Ресурс не найден (404).
        FaceitNonRetryable: Другая ошибка клиента (4xx).
    """
    return await _client.cached(
        cache_key, lambda: _do_faceit_get(path, api_key, params, cache_key, ttl)
    )


async def _do_faceit_get(
    path: str,
    api_key: str,
    params: dict[str, Any] | None,
    cache_key: str | None,
    ttl: int,
) -> dict[str, Any] | None:
    """Выполняет один HTTP-запрос к FACEIT."""
    url = f"{BASE_URL}{path}"
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}

    try:
        session = await _client.get_session()
        async with session.get(
            url,
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            status = response.status

            if status == 429:
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                logger.warning(
                    "FACEIT API rate limit (429): ждём %s сек перед повтором", retry_after
                )
                raise FaceitRateLimited(retry_after)

            if status == 404:
                raise FaceitNotFound(f"Ресурс не найден: {path}")

            if 400 <= status < 500:
                error_text = await response.text()
                logger.error("FACEIT API клиентская ошибка %s: %s", status, error_text[:200])
                raise FaceitNonRetryable(f"HTTP {status}")

            if status != 200:
                logger.error(f"HTTP ошибка FACEIT: {status}")
                return None

            data = await response.json()
            if not data:
                return None

            if cache_key:
                await save_to_cache(cache_key, data, ttl=ttl)

            return cast(dict[str, Any], data)

    except (FaceitRateLimited, FaceitNotFound, FaceitNonRetryable):
        raise
    except TimeoutError:
        logger.warning("Таймаут запроса к FACEIT API")
        return None
    except Exception as e:
        logger.error(f"Ошибка FACEIT API: {e}")
        return None


async def faceit_get_with_retry(
    path: str,
    api_key: str,
    params: dict[str, Any] | None = None,
    cache_key: str | None = None,
    ttl: int = 300,
    max_retries: int = 3,
) -> dict[str, Any] | None:
    """Повторяет запросы к FACEIT при временных ошибках.

    При ответе 429 использует Retry-After, при сетевых ошибках и 5xx
    удваивает задержку. Остальные ошибки 4xx завершают попытки.
    """
    return await _client.with_retry(
        lambda: faceit_get(path, api_key, params, cache_key, ttl), max_retries
    )
