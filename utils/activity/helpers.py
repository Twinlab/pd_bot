"""Фильтрация приложений и форматирование игрового времени."""

import discord

_APPLICATION_NAMES = frozenset({"minecraft bot"})
_APPLICATION_ROLE_NAMES = frozenset({"bot", "app", "application"})


def is_application(member: discord.Member) -> bool:
    """Определяет ботов и приложения по признаку Discord, имени или ролям."""
    if member.bot:
        return True

    if member.name.casefold() in _APPLICATION_NAMES:
        return True

    return any(role.name.casefold() in _APPLICATION_ROLE_NAMES for role in member.roles)


def format_time_short(seconds: int) -> str:
    """Переводит секунды в краткую запись длительности, например «1h 5m»."""
    if seconds <= 0:
        return "0m"

    if seconds < 60:
        return "<1m"

    hours, remainder = divmod(seconds, 3600)
    minutes, _ = divmod(remainder, 60)

    if hours > 0:
        if minutes > 0:
            return f"{hours}h {minutes}m"
        return f"{hours}h"
    return f"{minutes}m"
