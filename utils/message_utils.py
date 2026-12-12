"""Случайные ответы на сообщения отдельных участников."""

import logging
import random

import discord

from config import get_settings

logger = logging.getLogger("bot.utils.message_utils")


async def handle_message(message: discord.Message) -> None:
    """Проверяет правила автора по порядку и отправляет не более одного ответа."""
    user_id = message.author.id
    settings = get_settings()
    user_reactions = settings.reactions.user_reactions

    if user_id in user_reactions:
        reactions = user_reactions[user_id]
        for reaction in reactions:
            if not reaction.enabled:
                continue
            if random.random() < reaction.chance:
                try:
                    await message.channel.send(reaction.response)
                except discord.HTTPException as e:
                    logger.error(f"Не удалось отправить реакцию для пользователя {user_id}: {e}")
                break
