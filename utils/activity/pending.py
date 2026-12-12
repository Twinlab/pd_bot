"""Запись накопленных интервалов игры и голоса при отмене фоновых задач."""

import asyncio
from collections.abc import Awaitable, Callable


async def flush_pending[K](
    pending: dict[K, int], save: Callable[[K, int], Awaitable[None]]
) -> None:
    """Снимает с очереди только подтверждённые записи под блокировкой трекера.

    При отмене ждёт результат начатой записи. Иначе при выгрузке когу
    пришлось бы гадать, успел ли SQLite применить прибавку до отмены.
    """
    for key, seconds in list(pending.items()):
        write = asyncio.ensure_future(save(key, seconds))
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
                del pending[key]
            raise
        del pending[key]
