"""Привязки эмодзи к ролям для панели выдачи ролей."""

import logging
from typing import Any

from .models import RoleReaction

logger = logging.getLogger("bot.utils.role_reaction_data_manager")


class RoleReactionDataManager:
    """Хранит настройки панели и её привязки к ролям."""

    def __init__(self) -> None:
        """Инициализирует менеджер данных привязок эмодзи к ролям."""
        logger.info("Инициализация RoleReactionDataManager (Tortoise ORM)")

    async def get_message_info(
        self, guild_id: int, *, strict: bool = False
    ) -> tuple[int, int] | None:
        """Возвращает ID канала и сообщения с панелью ролей.

        Args:
            guild_id: ID сервера Discord.
            strict: Передавать ошибку БД вместо отсутствующего сообщения.

        Returns:
            Пара (channel_id, message_id) или None, если панели нет либо ошибка подавлена.
        """
        try:
            # Все привязки сервера относятся к одной панели.
            reaction = await RoleReaction.filter(guild_id=guild_id).first()
            if reaction:
                return reaction.channel_id, reaction.message_id
            return None
        except Exception as e:
            logger.error(
                f"Ошибка при получении информации о сообщении для сервера {guild_id}: {e}",
                exc_info=True,
            )
            if strict:
                raise
            return None

    async def add_role_reaction(
        self,
        guild_id: int,
        channel_id: int,
        message_id: int,
        emoji: str,
        role_id: int,
        description: str,
    ) -> bool:
        """Создаёт или обновляет привязку эмодзи к роли.

        Args:
            guild_id: ID сервера Discord.
            channel_id: ID канала, где находится сообщение.
            message_id: ID сообщения, к которому привязываются реакции.
            emoji: Эмодзи для реакции (в формате Unicode или ID кастомного эмодзи).
            role_id: ID роли, которая будет выдаваться при реакции.
            description: Описание роли для отображения в сообщении.

        Returns:
            True, если привязка добавлена успешно, False в случае ошибки.
        """
        try:
            await RoleReaction.update_or_create(
                guild_id=guild_id,
                message_id=message_id,
                emoji=emoji,
                defaults={
                    "channel_id": channel_id,
                    "role_id": role_id,
                    "description": description,
                },
            )
            logger.info(
                f"Добавлена привязка роли {role_id} к эмодзи {emoji} для сообщения {message_id}"
            )
            return True
        except Exception as e:
            logger.error(f"Ошибка при добавлении привязки роли: {e}", exc_info=True)
            return False

    async def remove_role_reaction(self, guild_id: int, emoji: str) -> bool:
        """Удаляет привязку и возвращает False при её отсутствии или ошибке БД."""
        try:
            deleted_count = await RoleReaction.filter(guild_id=guild_id, emoji=emoji).delete()
            if deleted_count > 0:
                logger.info(f"Удалена привязка для эмодзи {emoji} на сервере {guild_id}")
                return True
            else:
                logger.warning(
                    f"Привязка для удаления не найдена: сервер {guild_id}, эмодзи {emoji}"
                )
                return False
        except Exception as e:
            logger.error(f"Ошибка при удалении привязки роли: {e}", exc_info=True)
            return False

    async def get_all_role_reactions(self, guild_id: int) -> list[dict[str, Any]]:
        """Возвращает все привязки сервера в порядке ID сообщения и эмодзи. При ошибке — []."""
        result = []
        try:
            reactions = await RoleReaction.filter(guild_id=guild_id).order_by("message_id", "emoji")
            for row in reactions:
                result.append(
                    {
                        "channel_id": row.channel_id,
                        "message_id": row.message_id,
                        "emoji": row.emoji,
                        "role_id": row.role_id,
                        "description": row.description,
                    }
                )
            logger.debug(f"Загружено {len(result)} привязок ролей для сервера {guild_id}")
            return result
        except Exception as e:
            logger.error(
                f"Ошибка при получении привязок ролей для сервера {guild_id}: {e}", exc_info=True
            )
            return []
