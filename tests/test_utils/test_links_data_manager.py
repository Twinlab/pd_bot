"""Чтение игровых аккаунтов для профиля и карточек матчей."""

from unittest.mock import AsyncMock, patch

from utils.models import CsLink, Link
from utils.profile_accounts_data_manager import ProfileAccountsDataManager


async def test_get_dota_ids() -> None:
    with patch.object(Link, "filter") as query:
        values = AsyncMock(return_value=[987654321, 111111111])
        query.return_value.values_list = values

        assert await ProfileAccountsDataManager().get_dota_ids(123456789) == [987654321, 111111111]

    query.assert_called_once_with(discord_user_id=123456789)
    values.assert_awaited_once_with("steam_id", flat=True)


async def test_dota_read_error_returns_empty_list() -> None:
    with patch.object(Link, "filter", side_effect=RuntimeError("Database error")):
        assert await ProfileAccountsDataManager().get_dota_ids(123456789) == []


async def test_faceit_read_error_returns_empty_list() -> None:
    with patch.object(CsLink, "filter", side_effect=RuntimeError("Database error")):
        assert await ProfileAccountsDataManager().get_faceit_links(123456789) == []
