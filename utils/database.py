"""Подключение Tortoise ORM к SQLite."""

import logging
from pathlib import Path

from tortoise import Tortoise

logger: logging.Logger = logging.getLogger("bot.utils.database")

BASE_DIR: Path = Path(__file__).resolve().parent.parent
DB_PATH: Path = BASE_DIR / "data" / "bot_data.db"


async def initialize_database() -> None:
    """Открывает SQLite и создаёт отсутствующие таблицы."""
    try:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)

        # SQL рейтинга реакций и сохранённые даты используют UTC без суффикса часового пояса.
        await Tortoise.init(
            db_url=f"sqlite://{DB_PATH}",
            modules={"models": ["utils.models"]},
            use_tz=False,
        )
        await Tortoise.generate_schemas()

        # При кратковременной блокировке SQLite ждёт освобождения базы до пяти секунд.
        conn = Tortoise.get_connection("default")
        await conn.execute_script(
            "PRAGMA journal_mode=WAL;PRAGMA synchronous=NORMAL;PRAGMA busy_timeout=5000;"
        )
        logger.info(f"База данных инициализирована (Tortoise ORM, WAL): {DB_PATH}")

    except Exception as e:
        logger.critical(f"Критическая ошибка при инициализации базы данных: {e}", exc_info=True)
        raise


async def close_database() -> None:
    """Закрывает подключение к базе данных."""
    await Tortoise.close_connections()
    logger.info("Подключение к базе данных закрыто.")
