"""Подписки на Twitch и состояние уведомлений о трансляциях."""

import logging
import time
from typing import Any

from .models import TwitchStreamer

logger = logging.getLogger("bot.utils.twitch_data_manager")


class TwitchDataManager:
    """Хранит каналы уведомлений, статусы стримеров и время последней рассылки."""

    def __init__(self) -> None:
        """Инициализирует менеджер данных Twitch."""
        logger.info("Инициализация TwitchDataManager (Tortoise ORM)")

    async def add_streamer(
        self, guild_id: int, channel_id: int, twitch_username: str, twitch_id: str | None = None
    ) -> bool:
        """Создаёт или обновляет подписку на стримера.

        Args:
            guild_id: ID сервера Discord.
            channel_id: ID канала уведомлений.
            twitch_username: Логин Twitch без учёта регистра.
            twitch_id: ID пользователя Twitch, если он уже известен.

        Returns:
            True при успешной записи.
        """
        try:
            twitch_username = twitch_username.lower()

            # Смена канала не должна сбрасывать статус трансляции и время уведомления.
            await TwitchStreamer.update_or_create(
                guild_id=guild_id,
                twitch_username=twitch_username,
                defaults={
                    "channel_id": channel_id,
                    "twitch_id": twitch_id,
                },
            )
            logger.info(f"Добавлен/обновлен стример {twitch_username} для сервера {guild_id}")
            return True
        except Exception as e:
            logger.error(f"Ошибка при добавлении стримера {twitch_username}: {e}", exc_info=True)
            return False

    async def remove_streamer(self, guild_id: int, twitch_username: str) -> bool:
        """Снимает подписку. Возвращает False при её отсутствии или ошибке."""
        try:
            twitch_username = twitch_username.lower()
            deleted_count = await TwitchStreamer.filter(
                guild_id=guild_id, twitch_username=twitch_username
            ).delete()

            if deleted_count > 0:
                logger.info(f"Удален стример {twitch_username}")
                return True
            else:
                logger.warning(f"Стример {twitch_username} не найден")
                return False
        except Exception as e:
            logger.error(f"Ошибка при удалении стримера {twitch_username}: {e}", exc_info=True)
            return False

    async def get_streamers(self, guild_id: int) -> list[dict]:
        """Возвращает подписки сервера вместе с последними статусами трансляций."""
        streamers = []
        try:
            streamer_objs = await TwitchStreamer.filter(guild_id=guild_id)
            for obj in streamer_objs:
                streamers.append(
                    {
                        "guild_id": obj.guild_id,
                        "channel_id": obj.channel_id,
                        "twitch_username": obj.twitch_username,
                        "twitch_id": obj.twitch_id,
                        "is_live": obj.is_live,
                        "last_stream_id": obj.last_stream_id,
                        "last_notification_time": obj.last_notification_time,
                    }
                )

            logger.debug(f"Получено {len(streamers)} стримеров")
            return streamers
        except Exception as e:
            logger.error(f"Ошибка при получении стримеров: {e}", exc_info=True)
            return []

    async def update_streamer_status(
        self,
        twitch_username: str,
        guild_id: int,
        is_live: bool,
        stream_id: str | None = None,
    ) -> bool:
        """Обновляет статус стримера, сохраняя ID последней трансляции при уходе в офлайн.

        Returns:
            True, если запрос выполнился без ошибок.
        """
        try:
            twitch_username = twitch_username.lower()

            update_data: dict[str, Any] = {"is_live": is_live}
            if is_live and stream_id is not None:
                update_data["last_stream_id"] = stream_id

            await TwitchStreamer.filter(
                twitch_username=twitch_username,
                guild_id=guild_id,
            ).update(**update_data)

            logger.debug(
                f"Обновлен статус стримера {twitch_username}: {'онлайн' if is_live else 'оффлайн'}"
            )
            return True
        except Exception as e:
            logger.error(
                f"Ошибка при обновлении статуса стримера {twitch_username}: {e}", exc_info=True
            )
            return False

    async def update_notification_time(
        self, twitch_username: str, guild_id: int, stream_id: str | None = None
    ) -> bool:
        """Записывает время уведомления и ID трансляции, если он передан.

        Returns:
            True, если запрос выполнился без ошибок.
        """
        try:
            twitch_username = twitch_username.lower()
            current_time = int(time.time())

            update_data: dict[str, Any] = {"last_notification_time": current_time}
            if stream_id:
                update_data["last_stream_id"] = stream_id

            await TwitchStreamer.filter(twitch_username=twitch_username, guild_id=guild_id).update(
                **update_data
            )

            if stream_id:
                logger.debug(
                    f"Обновлено время уведомления и ID стрима ({stream_id}) "
                    f"для стримера {twitch_username}"
                )
            else:
                logger.debug(f"Обновлено время уведомления для стримера {twitch_username}")
            return True
        except Exception as e:
            logger.error(
                f"Ошибка при обновлении времени уведомления для {twitch_username}: {e}",
                exc_info=True,
            )
            return False

    async def update_twitch_id(self, twitch_username: str, guild_id: int, twitch_id: str) -> bool:
        """Сохраняет ID пользователя Twitch. Возвращает False при ошибке."""
        try:
            twitch_username = twitch_username.lower()
            await TwitchStreamer.filter(
                twitch_username=twitch_username,
                guild_id=guild_id,
            ).update(twitch_id=twitch_id)
            logger.debug(f"Обновлен Twitch ID для стримера {twitch_username}: {twitch_id}")
            return True
        except Exception as e:
            logger.error(
                f"Ошибка при обновлении Twitch ID для {twitch_username}: {e}", exc_info=True
            )
            return False
