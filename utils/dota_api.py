"""Клиент GraphQL API STRATZ и справочник предметов Dota 2."""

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
from utils.schemas import ConstantsResponse

logger = logging.getLogger("bot.utils.dota_api")
_client = GameApiClient(logger)
_ITEMS_KEY = "dota_items"


class StratzRateLimited(RateLimited):
    """Превышен лимит запросов Stratz."""

    def __init__(self, retry_after: float) -> None:
        super().__init__("Stratz", retry_after)


class StratzNonRetryable(NonRetryable):
    """Невозвратная ошибка Stratz API: 4xx (кроме 429), GraphQL-ошибки и т.п."""


async def close_session() -> None:
    """Закрывает сессию Stratz при остановке бота."""
    await _client.close()


async def query_api(
    query: str,
    url: str,
    headers: dict[str, str],
    variables: dict[str, Any] | None = None,
    cache_key: str | None = None,
) -> dict[str, Any] | None:
    """Отправляет запрос GraphQL к STRATZ, объединяя обращения с одним ключом кэша.

    Returns:
        Содержимое поля ``data`` или None при временной ошибке.

    Raises:
        StratzRateLimited: Превышен лимит запросов (429).
        StratzNonRetryable: Другая ошибка клиента (4xx) или ошибка GraphQL.
    """
    return await _client.cached(
        cache_key, lambda: _do_query_api(query, url, headers, variables, cache_key)
    )


async def _do_query_api(
    query: str,
    url: str,
    headers: dict[str, str],
    variables: dict[str, Any] | None,
    cache_key: str | None,
) -> dict[str, Any] | None:
    """Выполняет один HTTP-запрос к STRATZ."""
    request_headers = headers.copy()
    request_headers["User-Agent"] = "STRATZ_API"

    try:
        session = await _client.get_session()
        async with session.post(
            url,
            json={"query": query, "variables": variables},
            headers=request_headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            status = response.status

            # При ограничении частоты запросов задержку задаёт сервер.
            if status == 429:
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                logger.warning(
                    "Stratz API rate limit (429): ждём %s сек перед повтором",
                    retry_after,
                )
                raise StratzRateLimited(retry_after)

            if 400 <= status < 500:
                error_text = await response.text()
                logger.error("Stratz API клиентская ошибка %s: %s", status, error_text[:200])
                raise StratzNonRetryable(f"HTTP {status}")

            if status != 200:
                logger.error(f"HTTP ошибка: {status}")
                return None

            json_data = await response.json()

            if "errors" in json_data:
                logger.error(f"Ошибки GraphQL: {json_data['errors']}")
                raise StratzNonRetryable("GraphQL errors")

            data = json_data.get("data")
            if not data:
                return None

            if cache_key:
                await save_to_cache(cache_key, data)

            return cast(dict[str, Any], data)

    except (StratzRateLimited, StratzNonRetryable):
        raise
    except TimeoutError:
        logger.warning("Таймаут запроса к Stratz API")
        return None
    except Exception as e:
        logger.error(f"Ошибка API: {e}")
        return None


async def query_api_with_retry(
    query: str,
    url: str,
    headers: dict[str, str],
    variables: dict[str, Any] | None = None,
    cache_key: str | None = None,
    max_retries: int = 3,
) -> dict[str, Any] | None:
    """Повторяет запросы к STRATZ при временных ошибках.

    При ответе 429 использует Retry-After, при сетевых ошибках и 5xx
    удваивает задержку. Остальные ошибки 4xx и ошибки GraphQL завершают попытки.
    """
    return await _client.with_retry(
        lambda: query_api(query, url, headers, variables, cache_key), max_retries
    )


async def fetch_items_data(url: str, headers: dict[str, str]) -> dict[int, dict[str, str]]:
    """Возвращает справочник предметов Dota 2 с числовыми ID в качестве ключей."""
    data = await _client.cached(_ITEMS_KEY, lambda: _load_items(url, headers), share_attempt=True)
    # Вызывающие получают независимые словари, в JSON ключи всегда строковые.
    return {int(key): item.copy() for key, item in data.items()} if data else {}


async def _load_items(url: str, headers: dict[str, str]) -> dict[str, dict[str, str]]:
    query = """
    {
      constants {
        items {
          id
          name
          displayName
          image
        }
      }
    }
    """

    # Кэшируем готовый справочник после проверки ответа GraphQL.
    data = await query_api(query, url, headers)
    if not data:
        return {}

    try:
        response_model = ConstantsResponse.model_validate(data)

        items_dict = {}
        for item in response_model.constants.items:
            items_dict[str(item.id)] = {
                "name": item.name,
                "displayName": item.displayName or "",
                "image": item.image or "",
            }

        await save_to_cache(_ITEMS_KEY, items_dict, ttl=3000)

        return items_dict

    except Exception as e:
        logger.error(f"Ошибка валидации данных предметов: {e}")
        return {}
