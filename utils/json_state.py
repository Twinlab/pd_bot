"""Запись снимков бота. Блокировки и проверка формата остаются у владельцев файлов."""

import asyncio
import os
from pathlib import Path

from pydantic import BaseModel


def write_atomic(path: Path, state: BaseModel, *, indent: int | None = 2) -> None:
    """Заменяет JSON-файл после полной записи и синхронизации временного файла.

    Одновременные записи одного пути должен исключать вызывающий код.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        stream.write(state.model_dump_json(indent=indent))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


async def save_snapshot(path: Path, state: BaseModel, *, indent: int | None = 2) -> None:
    """Дожидается записи в потоке перед освобождением блокировки даже при отмене."""
    write = asyncio.create_task(asyncio.to_thread(write_atomic, path, state, indent=indent))
    try:
        await asyncio.shield(write)
    except asyncio.CancelledError:
        # Отмена ожидания сама по себе не останавливает поток с os.replace.
        await write
        raise
