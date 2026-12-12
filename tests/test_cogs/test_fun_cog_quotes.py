"""Выдача цитат из папок, подсказки к /quote и меню сообщения «В цитаты»."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from cogs.fun import FunCog
from utils import quotes_utils


@pytest.fixture
def fun_cog():
    """Фикстура для создания экземпляра FunCog."""
    bot = MagicMock(spec=commands.Bot)
    return FunCog(bot)


@pytest.fixture
def quote_ctx(fun_cog: FunCog) -> MagicMock:
    ctx = MagicMock(spec=commands.Context)
    ctx.command = fun_cog.quote
    ctx.guild = None
    ctx.send = AsyncMock()
    return ctx


class TestQuoteCommand:
    """Вызов команды без текстовых цитат в хранилище."""

    @patch("cogs.fun.scan_quotes_folders", return_value=[])
    async def test_quote_command_no_user_no_users_available(self, mock_scan, fun_cog, quote_ctx):
        with patch("cogs.fun.safe_send_error", new=AsyncMock()) as mock_error:
            await fun_cog.quote.callback(fun_cog, quote_ctx, None)

        mock_scan.assert_called_once()
        mock_error.assert_awaited_once_with(quote_ctx, "Цитаты не найдены.")

    @patch("cogs.fun.scan_quotes_folders", return_value=["user1", "user2"])
    @patch("cogs.fun.send_random_quote_image")
    @patch("cogs.fun.random.choice", return_value="user1")
    async def test_quote_command_no_user_with_users_available(
        self, mock_choice, mock_send, mock_scan, fun_cog, quote_ctx
    ):
        await fun_cog.quote.callback(fun_cog, quote_ctx, None)

        mock_scan.assert_called_once()
        mock_choice.assert_called_once_with(["user1", "user2"])
        mock_send.assert_awaited_once_with(quote_ctx, "user1")

    @patch("cogs.fun.validate_folder_exists", return_value=True)
    @patch("cogs.fun.send_random_quote_image")
    async def test_quote_command_with_valid_user(
        self, mock_send, mock_validate, fun_cog, quote_ctx
    ):
        await fun_cog.quote.callback(fun_cog, quote_ctx, "test_user")

        mock_validate.assert_called_once_with("test_user")
        mock_send.assert_awaited_once_with(quote_ctx, "test_user")

    @patch("cogs.fun.validate_folder_exists", return_value=False)
    async def test_quote_command_with_invalid_user(self, mock_validate, fun_cog, quote_ctx):
        with patch("cogs.fun.safe_send_error", new=AsyncMock()) as mock_error:
            await fun_cog.quote.callback(fun_cog, quote_ctx, "invalid_user")

        mock_validate.assert_called_once_with("invalid_user")
        mock_error.assert_awaited_once_with(
            quote_ctx, "Цитаты пользователя `invalid_user` не найдены."
        )

    @pytest.mark.asyncio
    @patch("cogs.fun.scan_quotes_folders")
    async def test_quote_autocomplete_no_input(self, mock_scan, fun_cog):
        """Тест автокомплита без ввода пользователя."""
        mock_scan.return_value = ["user1", "user2", "user3"]

        mock_interaction = MagicMock()

        result = await fun_cog.quote_autocomplete(mock_interaction, "")

        assert len(result) == 3
        assert all(choice.name in ["user1", "user2", "user3"] for choice in result)
        assert all(choice.value in ["user1", "user2", "user3"] for choice in result)

    @pytest.mark.asyncio
    @patch("cogs.fun.scan_quotes_folders")
    async def test_quote_autocomplete_with_filter(self, mock_scan, fun_cog):
        """Тест автокомплита с фильтрацией по вводу."""
        mock_scan.return_value = ["user1", "test_user", "another"]

        mock_interaction = MagicMock()

        result = await fun_cog.quote_autocomplete(mock_interaction, "user")

        # Должны вернуться только пользователи, содержащие "user"
        assert len(result) == 2
        user_names = [choice.name for choice in result]
        assert "user1" in user_names
        assert "test_user" in user_names
        assert "another" not in user_names

    @pytest.mark.asyncio
    @patch("cogs.fun.scan_quotes_folders")
    async def test_quote_autocomplete_limit_25(self, mock_scan, fun_cog):
        """Тест ограничения автокомплита до 25 вариантов."""
        # Создаем 30 пользователей
        users = [f"user{i}" for i in range(30)]
        mock_scan.return_value = users

        mock_interaction = MagicMock()

        result = await fun_cog.quote_autocomplete(mock_interaction, "")

        # Должно вернуться максимум 25 вариантов
        assert len(result) <= 25

    @pytest.mark.asyncio
    @patch("cogs.fun.scan_quotes_folders")
    async def test_quote_autocomplete_error_handling(self, mock_scan, fun_cog):
        """Тест обработки ошибок в автокомплите."""
        mock_scan.side_effect = Exception("Test error")

        mock_interaction = MagicMock()

        result = await fun_cog.quote_autocomplete(mock_interaction, "test")

        # При ошибке должен вернуться пустой список
        assert result == []

    @pytest.mark.asyncio
    @patch("cogs.fun.scan_quotes_folders")
    async def test_quote_autocomplete_case_insensitive(self, mock_scan, fun_cog):
        """Тест регистронезависимой фильтрации в автокомплите."""
        mock_scan.return_value = ["TestUser", "UPPERCASE", "lowercase"]

        mock_interaction = MagicMock()

        # Тестируем поиск в нижнем регистре
        result = await fun_cog.quote_autocomplete(mock_interaction, "test")

        assert len(result) == 1
        assert result[0].name == "TestUser"

        # Тестируем поиск в верхнем регистре
        result = await fun_cog.quote_autocomplete(mock_interaction, "UPPER")

        assert len(result) == 1
        assert result[0].name == "UPPERCASE"


@pytest.mark.parametrize("user", ["test_user", None])
async def test_quote_sends_original_attachment(
    fun_cog: FunCog,
    quote_ctx: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    user: str | None,
) -> None:
    """Проверяет путь от вызова команды до байтов старой картинки без подмены выдачи."""
    monkeypatch.setattr(quotes_utils, "_folder_listing_cache", {})
    monkeypatch.setattr(quotes_utils, "_folders_list_cache", None)
    monkeypatch.setattr(quotes_utils, "get_quotes_path", lambda: tmp_path)
    folder = tmp_path / "test_user"
    folder.mkdir()
    (folder / "original.PNG").write_bytes(b"image")
    (folder / "skip.txt").write_bytes(b"other")

    await fun_cog.quote.callback(fun_cog, quote_ctx, user)

    quote_ctx.send.assert_awaited_once()
    sent = quote_ctx.send.await_args.kwargs
    assert sent["file"].filename == "original.PNG"
    assert sent["file"].fp.read() == b"image"
    assert sent["ephemeral"] is False
    assert "embed" not in sent


class TestAddQuoteContextMenu:
    """Тесты контекст-меню «В цитаты»."""

    @pytest.mark.asyncio
    async def test_success(self, fun_cog):
        """Меню передаёт сообщение в личный предпросмотр без прямого сохранения."""
        service = MagicMock()
        service.start_preview = AsyncMock()
        fun_cog._quotes = service
        interaction = MagicMock(spec=discord.Interaction)
        message = MagicMock(spec=discord.Message)

        await fun_cog.add_quote_context_menu(interaction, message)

        service.start_preview.assert_awaited_once_with(interaction, message)
        service.commit.assert_not_called()

    @pytest.mark.asyncio
    @patch("cogs.fun.safe_send_error", new_callable=AsyncMock)
    async def test_invalid_source_reports_error(self, mock_err, fun_cog):
        """Отказ проверки источника показывается через общий обработчик ответа."""
        service = MagicMock()
        service.start_preview = AsyncMock(side_effect=ValueError("Выбери текстовое сообщение."))
        fun_cog._quotes = service
        interaction = MagicMock(spec=discord.Interaction)
        message = MagicMock(spec=discord.Message)

        await fun_cog.add_quote_context_menu(interaction, message)

        mock_err.assert_awaited_once_with(interaction, "Выбери текстовое сообщение.")
