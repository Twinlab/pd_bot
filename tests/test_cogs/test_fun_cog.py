"""Тесты для кога FunCog."""

from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from cogs.fun import FunCog


class TestFunCogInit:
    """Тесты для инициализации и выгрузки FunCog."""

    def test_fun_cog_init(self, mock_bot):
        """Тест инициализации кога."""
        fun_cog = FunCog(mock_bot)

        assert fun_cog.bot == mock_bot

    @pytest.mark.asyncio
    async def test_fun_cog_unload(self, mock_bot):
        """Тест выгрузки кога."""
        fun_cog = FunCog(mock_bot)

        with patch("cogs.fun.logger") as mock_logger:
            await fun_cog.cog_unload()

            mock_logger.info.assert_called_once()
            assert "выгружен" in mock_logger.info.call_args[0][0]


class TestEventHandlers:
    """Тесты для обработчика событий FunCog."""

    @pytest.mark.asyncio
    async def test_on_message_delete(self, mock_bot, mock_message):
        """Тест обработчика on_message_delete."""
        fun_cog = FunCog(mock_bot)

        with patch("cogs.fun.save_deleted_message") as mock_save:
            await fun_cog.on_message_delete(mock_message)

            mock_save.assert_called_once_with(mock_message)


class TestCommands:
    """Тесты для команд FunCog."""

    @pytest.mark.asyncio
    async def test_deathbattle_command(self, mock_bot, mock_context, mock_member):
        """Тест команды deathbattle."""
        fun_cog = FunCog(mock_bot)

        with patch("cogs.fun.run_battle") as mock_run_battle:
            # Вызываем метод напрямую, а не через команду
            await fun_cog.deathbattle.callback(fun_cog, mock_context, mock_member, None)

            mock_run_battle.assert_called_once_with(mock_context, mock_member, None)

    @pytest.mark.asyncio
    async def test_snipe_command(self, mock_bot, mock_context):
        """Тест команды snipe."""
        fun_cog = FunCog(mock_bot)

        with patch("cogs.fun.show_sniped_message") as mock_show:
            # Вызываем метод напрямую, а не через команду
            await fun_cog.snipe.callback(fun_cog, mock_context)

            mock_show.assert_called_once_with(mock_context)

    @pytest.mark.asyncio
    async def test_penis_command(self, mock_bot, mock_context, mock_member):
        """Тест команды penis."""
        fun_cog = FunCog(mock_bot)

        with patch("cogs.fun.measure_penis") as mock_measure:
            # Вызываем метод напрямую, а не через команду
            await fun_cog.penis.callback(fun_cog, mock_context, mock_member)

            mock_measure.assert_called_once_with(mock_context, mock_member)

    @pytest.mark.asyncio
    async def test_avatar_command(self, mock_bot, mock_context, mock_member):
        """Тест команды avatar."""
        fun_cog = FunCog(mock_bot)

        with patch("cogs.fun.display_avatar") as mock_display:
            # Вызываем метод напрямую, а не через команду
            await fun_cog.avatar.callback(fun_cog, mock_context, mock_member)

            mock_display.assert_called_once_with(mock_context, mock_member)


# Локальный cog_command_error удалён — обработка ошибок централизована
# в handlers/events.py (`on_command_error`).
