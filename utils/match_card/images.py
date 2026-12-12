"""Загрузка и кэширование изображений для карточек матчей.

Если изображение недоступно, рендер использует запасной фон или заглушку.
"""

import asyncio
import logging
from collections import OrderedDict
from pathlib import Path

import aiohttp

from utils.game_api import SharedRequests

logger = logging.getLogger("bot.utils.match_card.images")

_MAPS_DIR = Path(__file__).resolve().parent / "assets" / "maps"

_session: aiohttp.ClientSession | None = None
_session_lock: asyncio.Lock | None = None
_cache: OrderedDict[str, bytes] = OrderedDict()
_downloads = SharedRequests[bytes]()
_MAX_BYTES = 8 * 1024 * 1024
_CACHE_MAX_BYTES = 32 * 1024 * 1024
_CACHE_MAX_ENTRIES = 256


def _lock() -> asyncio.Lock:
    global _session_lock
    if _session_lock is None:
        _session_lock = asyncio.Lock()
    return _session_lock


async def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is not None and not _session.closed:
        return _session
    async with _lock():
        if _session is None or _session.closed:
            _session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15, connect=5),
                connector=aiohttp.TCPConnector(limit=4),
            )
    return _session


async def close_session() -> None:
    """Закрывает шаренную aiohttp-сессию (при выгрузке кога)."""
    global _session
    if _session and not _session.closed:
        await _session.close()
    _session = None


async def fetch_image_bytes(url: str | None) -> bytes | None:
    """Загружает изображение с кэшированием по URL или возвращает None при сбое."""
    if not url:
        return None
    if url in _cache:
        _cache.move_to_end(url)
        return _cache[url]

    try:
        # Ожидающий запрос не должен заново открыть сессию во время остановки.
        session = await _get_session()
        return await _downloads.run(url, lambda: _download_image(session, url))
    except Exception as e:
        logger.debug("Не удалось загрузить картинку %s: %s", url, e)
        return None


async def _download_image(session: aiohttp.ClientSession, url: str) -> bytes | None:
    async with session.get(url) as resp:
        if resp.status != 200:
            logger.debug("Картинка %s вернула HTTP %s", url, resp.status)
            return None
        data = bytearray()
        async for chunk in resp.content.iter_chunked(64 * 1024):
            if len(data) + len(chunk) > _MAX_BYTES:
                return None
            data.extend(chunk)
        if not data:
            return None

    result = bytes(data)
    _cache[url] = result
    cache_bytes = sum(len(value) for value in _cache.values())
    while len(_cache) > _CACHE_MAX_ENTRIES or cache_bytes > _CACHE_MAX_BYTES:
        _, evicted = _cache.popitem(last=False)
        cache_bytes -= len(evicted)
    return result


def load_map_image(map_name: str) -> bytes | None:
    """Читает локальное изображение карты CS2 по имени без префикса ``de_``."""
    for ext in ("jpg", "jpeg", "png", "webp"):
        path = _MAPS_DIR / f"{map_name}.{ext}"
        if path.exists():
            try:
                return path.read_bytes()
            except OSError as e:
                logger.debug("Не удалось прочитать сплеш карты %s: %s", path, e)
                return None
    return None


def item_image_url(item_name: str) -> str:
    """Строит ссылку на иконку по внутреннему имени предмета Dota, например ``item_blink``."""
    short = item_name.removeprefix("item_")
    return f"https://cdn.cloudflare.steamstatic.com/apps/dota2/images/dota_react/items/{short}.png"
