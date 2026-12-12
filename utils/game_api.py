"""Управление HTTP-сессиями, кэшем и повторами запросов к игровым API."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, cast
from weakref import WeakValueDictionary

import aiohttp

from utils.models import APICache

logger = logging.getLogger("bot.utils.game_api")

CACHE_TTL = 300
_MAX_RETRY_AFTER_SECONDS = 60.0
_DEFAULT_RETRY_AFTER = 5.0
_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=10)
_CONNECTOR_LIMIT = 20

type Response = dict[str, Any] | None
type Request = Callable[[], Awaitable[Response]]


class RateLimited(Exception):
    """Сервис ограничил частоту запросов и указал задержку повтора."""

    def __init__(self, service: str, retry_after: float) -> None:
        super().__init__(f"{service} rate limit, retry after {retry_after}s")
        self.retry_after = retry_after


class NonRetryable(Exception):
    """Повтор того же запроса не устранит ошибку."""


async def prune_expired_cache() -> int:
    """Удаляет просроченные записи кэша и возвращает их количество."""
    try:
        now = time.time()
        all_entries = await APICache.all().only("key", "timestamp", "ttl")
        expired_keys = [e.key for e in all_entries if e.timestamp + e.ttl <= now]
        if not expired_keys:
            return 0
        deleted = await APICache.filter(key__in=expired_keys).delete()
        logger.info(f"prune_expired_cache: удалено {deleted} протухших записей.")
        return deleted
    except Exception as e:
        logger.error(f"Ошибка prune_expired_cache: {e}", exc_info=True)
        return 0


async def get_cached_response(key: str) -> dict[str, Any] | None:
    """Получает данные из кэша БД, если они актуальны."""
    try:
        cache_entry = await APICache.get_or_none(key=key)
        if cache_entry:
            current_time = time.time()
            if cache_entry.timestamp + cache_entry.ttl > current_time:
                logger.debug(f"Кэш найден для {key}")
                return cast(dict[str, Any], cache_entry.data)
            else:
                await cache_entry.delete()
    except Exception as e:
        logger.error(f"Ошибка при чтении кэша: {e}")
    return None


async def save_to_cache(key: str, data: dict[str, Any], ttl: int = CACHE_TTL) -> None:
    """Сохраняет данные в кэш БД."""
    try:
        await APICache.update_or_create(
            key=key,
            defaults={
                "data": data,
                "timestamp": time.time(),
                "ttl": ttl,
            },
        )
        logger.debug(f"Сохранено в кэш: {key}")
    except Exception as e:
        logger.error(f"Ошибка при сохранении кэша: {e}")


def parse_retry_after(value: str | None) -> float:
    """Читает Retry-After в секундах с учётом верхней границы и значения по умолчанию."""
    if not value:
        return _DEFAULT_RETRY_AFTER
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return _DEFAULT_RETRY_AFTER
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


@dataclass(slots=True, weakref_slot=True)
class _Attempt[T]:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    value: T | None = None
    error: Exception | None = None


class SharedRequests[T]:
    """Объединяет только одновременные обращения без хранения результатов между ними."""

    def __init__(self) -> None:
        self._active: WeakValueDictionary[str, _Attempt[T]] = WeakValueDictionary()

    async def run(self, key: str, fetch: Callable[[], Awaitable[T | None]]) -> T | None:
        """Делит результат одной попытки между ожидающими, даже если она не удалась."""
        attempt = self._active.setdefault(key, _Attempt())
        async with attempt.lock:
            if self._active.get(key) is attempt:
                # После отмены владельца продолжит следующий ожидающий. Без ожидающих
                # слабая ссылка освободит ключ, отдельная фоновая задача не нужна.
                try:
                    attempt.value = await fetch()
                except Exception as exc:
                    attempt.error = exc
                del self._active[key]
        if attempt.error is not None:
            try:
                raise attempt.error
            finally:
                # Иначе traceback удерживает через attempt буфер недокачанной картинки до GC.
                del attempt
        return attempt.value


class GameApiClient:
    """Управляет отдельной HTTP-сессией и блокировками одного игрового сервиса."""

    def __init__(self, service_logger: logging.Logger) -> None:
        self._logger = service_logger
        self._session: aiohttp.ClientSession | None = None
        self._session_lock = asyncio.Lock()
        self._generation = 0
        self._shared = SharedRequests[dict[str, Any]]()
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def get_session(self) -> aiohttp.ClientSession:
        """Открывает одну сессию на сервис при первом запросе или после закрытия."""
        if self._session is not None and not self._session.closed:
            return self._session
        async with self._session_lock:
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession(
                    timeout=_TIMEOUT, connector=aiohttp.TCPConnector(limit=_CONNECTOR_LIMIT)
                )
            return self._session

    async def close(self) -> None:
        """Закрывает соединения этого сервиса."""
        self._generation += 1
        session, self._session = self._session, None
        if session is not None and not session.closed:
            await session.close()

    async def cached(
        self, key: str | None, request: Request, *, share_attempt: bool = False
    ) -> Response:
        """Проверяет кэш и сериализует запросы по одному ключу.

        По умолчанию после сбоя каждый ожидающий может повторить запрос.
        При share_attempt все ожидающие получают один результат, в том числе ошибку.
        Сервис сам решает, какие данные сохранять и на какой срок.
        """
        if key is None:
            return await request()
        generation = self._generation

        async def load() -> Response:
            cached = await get_cached_response(key)
            # За время ожидания ключа или SQLite бот мог уже закрыть HTTP-клиент.
            if cached is not None or generation != self._generation:
                return cached
            return await request()

        if share_attempt:
            return await self._shared.run(key, load)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            return await load()

    async def with_retry(self, request: Request, max_retries: int) -> Response:
        """Повторяет временные сбои с удвоением задержки, а для 429 учитывает Retry-After."""
        retry_delay = 1.0
        for attempt in range(max_retries):
            try:
                result = await request()
            except RateLimited as exc:
                await asyncio.sleep(exc.retry_after)
                continue
            except NonRetryable:
                return None

            if result is not None:
                return result
            if attempt < max_retries - 1:
                self._logger.warning(
                    "Попытка %s/%s не удалась. Ждём %sс...", attempt + 1, max_retries, retry_delay
                )
                await asyncio.sleep(retry_delay)
                retry_delay *= 2
        return None
