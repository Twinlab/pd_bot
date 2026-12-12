"""Общие проверки на изолированной SQLite для менеджеров и профилей."""

from collections.abc import AsyncIterator

import pytest
from tortoise import Tortoise
from tortoise.backends.base.client import BaseDBAsyncClient


@pytest.fixture
async def stats_db() -> AsyncIterator[BaseDBAsyncClient]:
    """Создаёт временную схему статистики в памяти, без доступа к рабочей базе."""
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["utils.models"]})
    try:
        await Tortoise.generate_schemas()
        yield Tortoise.get_connection("default")
    finally:
        await Tortoise.close_connections()
