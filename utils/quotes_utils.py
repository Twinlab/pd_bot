"""Работа с коллекциями цитат в папках изображений."""

import asyncio
import io
import logging
import random
import time
from collections.abc import Iterator
from pathlib import Path

import discord
from discord.ext import commands

from config.settings import get_settings

logger = logging.getLogger("bot.utils.quotes_utils")

# Состав папок меняется редко, поэтому не сканируем диск при каждом запросе.
_FOLDER_CACHE_TTL = 60.0
_folder_listing_cache: dict[str, tuple[float, list[Path]]] = {}
_folders_list_cache: tuple[float, list[str]] | None = None


class QuotesError(Exception):
    """Ошибка чтения старой коллекции цитат."""


class FolderNotFoundError(QuotesError):
    """Исключение для случаев, когда папка не найдена."""


class NoImagesFoundError(QuotesError):
    """Исключение для случаев, когда в папке нет изображений."""


def get_quotes_path() -> Path:
    """Возвращает корневую папку коллекций цитат."""
    return Path(get_settings().fun.quotes.assets_path)


def get_supported_extensions() -> list[str]:
    """Возвращает разрешённые расширения изображений с точкой."""
    return get_settings().fun.quotes.supported_extensions


def _image_files(folder: Path, extensions: list[str]) -> Iterator[Path]:
    for file in folder.iterdir():
        if file.is_file() and file.suffix.lower() in extensions:
            yield file


def scan_quotes_folders() -> list[str]:
    """Возвращает отсортированные имена папок с доступными изображениями."""
    global _folders_list_cache
    now = time.monotonic()
    if _folders_list_cache is not None:
        ts, cached = _folders_list_cache
        if now - ts < _FOLDER_CACHE_TTL:
            return list(cached)

    quotes_path = get_quotes_path()
    supported_extensions = get_supported_extensions()

    if not quotes_path.exists():
        logger.warning(f"Папка quotes не найдена: {quotes_path}")
        _folders_list_cache = (now, [])
        return []

    try:
        folders = sorted(
            item.name
            for item in quotes_path.iterdir()
            if item.is_dir() and any(_image_files(item, supported_extensions))
        )
    except Exception as e:
        logger.error(f"Ошибка при сканировании папок quotes: {e}", exc_info=True)
        return []

    _folders_list_cache = (now, list(folders))
    logger.info(f"Найдено папок с изображениями: {len(folders)}")
    return folders


def validate_folder_exists(folder_name: str) -> bool:
    """Проверяет, что папка находится внутри коллекции и содержит изображения."""
    if not folder_name:
        return False

    quotes_path = get_quotes_path()
    folder_path = quotes_path / folder_name
    supported_extensions = get_supported_extensions()

    # Имя папки приходит от пользователя и может содержать переходы в родительский каталог.
    try:
        folder_path.resolve().relative_to(quotes_path.resolve())
    except ValueError:
        logger.warning(f"Попытка path traversal: {folder_name}")
        return False

    if not folder_path.exists() or not folder_path.is_dir():
        return False

    try:
        return any(_image_files(folder_path, supported_extensions))
    except Exception as e:
        logger.error(f"Ошибка при проверке папки {folder_name}: {e}")
        return False


def get_images_from_folder(folder_name: str) -> list[Path]:
    """Возвращает копию списка изображений, сохраняя порядок файлов в папке.

    Raises:
        FolderNotFoundError: Папка не прошла проверку доступности.
        NoImagesFoundError: В папке не осталось изображений или её не удалось прочитать.
    """
    now = time.monotonic()
    cached = _folder_listing_cache.get(folder_name)
    if cached is not None:
        ts, images = cached
        if now - ts < _FOLDER_CACHE_TTL:
            if not images:
                raise NoImagesFoundError(f"В папке '{folder_name}' не найдено изображений")
            return list(images)

    if not validate_folder_exists(folder_name):
        raise FolderNotFoundError(f"Папка '{folder_name}' не найдена или не содержит изображений")

    quotes_path = get_quotes_path()
    folder_path = quotes_path / folder_name
    supported_extensions = get_supported_extensions()

    try:
        images = list(_image_files(folder_path, supported_extensions))
    except Exception as e:
        logger.error(f"Ошибка при получении изображений из папки {folder_name}: {e}")
        raise NoImagesFoundError(f"Не удалось получить изображения из папки '{folder_name}'") from e

    if not images:
        _folder_listing_cache[folder_name] = (now, [])
        raise NoImagesFoundError(f"В папке '{folder_name}' не найдено изображений")

    _folder_listing_cache[folder_name] = (now, list(images))
    return images


def get_random_image_from_folder(folder_name: str) -> Path:
    """Выбирает случайное изображение из доступной коллекции."""
    selected_image = random.choice(get_images_from_folder(folder_name))
    logger.info(f"Выбрано случайное изображение: {selected_image.name} из папки {folder_name}")
    return selected_image


async def send_random_quote_image(ctx: commands.Context, folder_name: str) -> None:
    """Отправляет изображение из старой коллекции файлом, а ошибки показывает только автору."""
    try:
        image_path = get_random_image_from_folder(folder_name)
        image_data = await asyncio.to_thread(image_path.read_bytes)
        file = discord.File(io.BytesIO(image_data), filename=image_path.name)
        await ctx.send(file=file, ephemeral=False)
        logger.info(f"Отправлено изображение {image_path.name} из папки {folder_name}")
        return
    except (FolderNotFoundError, NoImagesFoundError) as e:
        title = "❌ Ошибка"
        description = str(e)
        logger.warning(f"Ошибка при отправке изображения: {description}")
    except Exception as e:
        logger.error(f"Неожиданная ошибка при отправке изображения: {e}", exc_info=True)
        title = "❌ Произошла ошибка"
        description = "Не удалось отправить изображение. Попробуйте позже."

    error_embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color(int(get_settings().colors.error[1:], 16)),
    )
    await ctx.send(embed=error_embed, ephemeral=True)
