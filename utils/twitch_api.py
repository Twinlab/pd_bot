"""Авторизация, поиск пользователей и проверка трансляций Twitch."""

import logging
import time
from typing import Any, cast

import aiohttp

logger = logging.getLogger("bot.utils.twitch_api")

# Зависший запрос не должен останавливать следующие проверки трансляций.
_TWITCH_TIMEOUT = aiohttp.ClientTimeout(total=15, connect=5)


class TwitchAPI:
    """Клиент Twitch Helix с автоматическим обновлением токена приложения."""

    def __init__(self, client_id: str, client_secret: str):
        """Настраивает клиент с учётными данными приложения Twitch."""
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token: str | None = None
        self.token_expires_at: float = 0
        self.base_url: str = "https://api.twitch.tv/helix"
        self.auth_url: str = "https://id.twitch.tv/oauth2/token"
        self.session: aiohttp.ClientSession | None = None

    def _ensure_session(self) -> aiohttp.ClientSession:
        """Гарантирует наличие открытой сессии с настроенным таймаутом."""
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(timeout=_TWITCH_TIMEOUT)
        return self.session

    async def initialize(self) -> None:
        """Открывает сессию и запрашивает токен приложения."""
        self._ensure_session()
        await self.get_access_token()

    async def close(self) -> None:
        """Закрывает HTTP-сессию клиента."""
        if self.session and not self.session.closed:
            await self.session.close()
        self.session = None

    async def get_access_token(self) -> bool:
        """Обновляет токен при необходимости и возвращает признак его доступности."""
        if self.access_token and time.time() < self.token_expires_at:
            return True

        try:
            self._ensure_session()

            params = {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "client_credentials",
            }

            async with self.session.post(self.auth_url, params=params) as response:
                if response.status == 200:
                    data = await response.json()
                    self.access_token = data["access_token"]
                    # Обновляем токен за 10 минут до истечения срока действия.
                    self.token_expires_at = time.time() + data["expires_in"] - 600
                    logger.info("Получен новый токен доступа Twitch API")
                    return True
                else:
                    error_text = await response.text()
                    logger.error(
                        f"Ошибка при получении токена доступа: {response.status} - {error_text}"
                    )
                    return False
        except TimeoutError:
            logger.error("Таймаут при получении токена Twitch API (>%s)", _TWITCH_TIMEOUT.total)
            return False
        except Exception as e:
            logger.error(f"Исключение при получении токена доступа: {e}", exc_info=True)
            return False

    async def _make_request(
        self, endpoint: str, params: dict[str, Any] | None = None, *, _retry: bool = True
    ) -> dict[str, Any] | None:
        """Запрашивает данные Helix с одной попыткой повторной авторизации при 401."""
        if not await self.get_access_token():
            return None

        url = f"{self.base_url}/{endpoint}"
        headers = {"Client-ID": self.client_id, "Authorization": f"Bearer {self.access_token}"}

        try:
            self._ensure_session()

            async with self.session.get(url, headers=headers, params=params) as response:
                if response.status == 200:
                    json_response = await response.json()
                    if not isinstance(json_response, dict):
                        logger.error(
                            f"Ответ API не является словарем: {type(json_response)} для {url}"
                        )
                        return None
                    return cast(dict[str, Any], json_response)
                elif response.status == 401:
                    if _retry:
                        logger.warning("Токен доступа истек, получаем новый")
                        self.access_token = None
                        if await self.get_access_token():
                            return await self._make_request(endpoint, params, _retry=False)
                    else:
                        logger.error("Повторная авторизация не удалась (401)")
                    return None
                else:
                    error_text = await response.text()
                    logger.error(f"Ошибка API: {response.status} - {error_text}")
                    return None
        except TimeoutError:
            logger.error("Таймаут запроса к Twitch API (>%s сек): %s", _TWITCH_TIMEOUT.total, url)
            return None
        except Exception as e:
            logger.error(f"Исключение при запросе к API: {e}", exc_info=True)
            return None

    async def get_users(self, usernames: list[str]) -> list[dict]:
        """Возвращает найденные профили Twitch по логинам."""
        if not usernames:
            return []

        # Twitch API позволяет запрашивать до 100 пользователей за раз
        chunk_size = 100
        all_users = []

        for i in range(0, len(usernames), chunk_size):
            chunk = usernames[i : i + chunk_size]
            params = {"login": chunk}

            response = await self._make_request("users", params)
            if response and "data" in response:
                all_users.extend(response["data"])

        return all_users

    async def get_streams(self, user_ids: list[str]) -> list[dict]:
        """Возвращает активные трансляции по ID пользователей Twitch."""
        if not user_ids:
            return []

        # Twitch API позволяет запрашивать до 100 стримов за раз
        chunk_size = 100
        all_streams = []

        for i in range(0, len(user_ids), chunk_size):
            chunk = user_ids[i : i + chunk_size]
            params = {"user_id": chunk}

            response = await self._make_request("streams", params)
            if response and "data" in response:
                all_streams.extend(response["data"])

        return all_streams

    async def get_user_by_username(self, username: str) -> dict | None:
        """Возвращает профиль Twitch по логину или None при отсутствии данных."""
        users = await self.get_users([username])
        return users[0] if users else None

    async def is_user_live(self, user_id: str) -> tuple[bool, dict | None]:
        """Проверяет наличие активной трансляции пользователя.

        Returns:
            Признак активности и данные трансляции либо ``(False, None)``,
            если API не вернул трансляцию.
        """
        streams = await self.get_streams([user_id])
        if streams:
            return True, streams[0]
        return False, None
