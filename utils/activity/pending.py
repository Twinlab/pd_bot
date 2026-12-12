"""Запись накопленных интервалов игры и голоса при отмене фоновых задач."""

import asyncio
from collections.abc import Awaitable, Callable
from itertools import batched

# Четыре параметра на строку. Оставляем запас даже для SQLite с лимитом 999.
_BATCH_SIZE = 128


async def flush_pending[K](
    pending: dict[K, int], save: Callable[[dict[K, int]], Awaitable[None]]
) -> None:
    """Снимает с очереди только подтверждённые записи под блокировкой трекера.

    При отмене ждёт результат начатой записи. Иначе при выгрузке когу
    пришлось бы гадать, успел ли SQLite применить прибавку до отмены.
    """
    # Каждый пакет записывается атомарно. Успешные пакеты не повторяем,
    # даже если следующий не удалось записать.
    for keys in batched(tuple(pending), _BATCH_SIZE, strict=False):
        write = asyncio.ensure_future(save({key: pending[key] for key in keys}))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            while not write.done():
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not write.cancelled() and write.exception() is None:
                for key in keys:
                    del pending[key]
            raise
        for key in keys:
            del pending[key]
