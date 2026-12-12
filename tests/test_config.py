"""Загрузка и кэширование конфигурации бота."""

import os
from unittest.mock import mock_open, patch

import pytest
import yaml
from pydantic import ValidationError

from config import BotSettings, get_settings, reload_settings


@pytest.fixture(autouse=True)
def config_environment():
    """Каждая проверка задаёт свои переменные и подменяет только файл настроек."""
    with patch.dict(
        os.environ, {"BOT_TOKEN": "test_token", "STRATZ_API_KEY": "test_key"}, clear=True
    ):
        yield


def test_get_settings_loads_yaml_once_and_can_reload(monkeypatch):
    values = {"channels": {"logging": 123, "twitch": 456}, "timeouts": {"log_check_interval": 5}}
    with (
        patch("pathlib.Path.exists", return_value=True),
        patch("builtins.open", mock_open(read_data=yaml.safe_dump(values))) as read_file,
    ):
        settings = get_settings()
        assert settings.bot_token == "test_token"
        assert settings.stratz_api_key == "test_key"
        assert settings.channels.logging == 123
        assert settings.channels.twitch == 456
        assert settings.timeouts.log_check_interval == 5
        monkeypatch.setenv("BOT_PREFIX", "?")
        assert get_settings() is settings
        read_file.assert_called_once()

        reload_settings()
        assert get_settings() is not settings
        assert get_settings().prefix == "?"
        assert read_file.call_count == 2


def test_missing_credentials_use_placeholders(monkeypatch):
    monkeypatch.delenv("BOT_TOKEN")
    monkeypatch.delenv("STRATZ_API_KEY")
    settings = BotSettings()
    assert settings.bot_token == "test_token_here"
    assert settings.stratz_api_key == "test_stratz_key_here"


def test_missing_yaml_uses_environment_and_defaults():
    with patch("pathlib.Path.exists", return_value=False):
        settings = BotSettings.load_from_yaml()
    assert settings.bot_token == "test_token"
    assert settings.stratz_api_key == "test_key"
    assert settings.prefix == "!"
    assert settings.channels.logging == 0


def test_yaml_overrides_defaults():
    values = {"channels": {"logging": 987}, "colors": {"default": "#ff0000"}}
    with (
        patch("pathlib.Path.exists", return_value=True),
        patch("builtins.open", mock_open(read_data=yaml.safe_dump(values))),
    ):
        settings = BotSettings.load_from_yaml()
    assert settings.channels.logging == 987
    assert settings.colors.default == "#ff0000"


def test_environment_overrides_defaults(monkeypatch):
    monkeypatch.setenv("BOT_PREFIX", "?")
    monkeypatch.setenv("CHANNELS__LOGGING", "123")
    settings = BotSettings()
    assert settings.prefix == "?"
    assert settings.channels.logging == 123


def test_get_discord_color():
    settings = BotSettings()
    assert settings.get_discord_color("error").value == int(settings.colors.error[1:], 16)


def test_messages_structure():
    messages = BotSettings().messages
    assert "no_permissions" in messages.errors
    assert "twitch_api_not_configured" in messages.errors
    assert "purge_complete" in messages.success
    assert "restart_initiated" in messages.success


def test_config_validation():
    with (
        patch("pathlib.Path.exists", return_value=True),
        patch("builtins.open", mock_open(read_data="timeouts: {log_check_interval: invalid}")),
        pytest.raises(ValidationError, match="timeouts.log_check_interval"),
    ):
        BotSettings.load_from_yaml()
