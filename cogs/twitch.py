"""Отслеживание каналов Twitch и уведомления о начале трансляций."""

import asyncio
import datetime
import logging
from datetime import UTC
from typing import Any, TypedDict

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import get_settings
from utils.error_handler import handle_app_command_error, safe_send_error
from utils.twitch_api import TwitchAPI
from utils.twitch_data_manager import TwitchDataManager
from utils.ui import image_card

logger = logging.getLogger("bot.cogs.twitch")


class _StreamState(TypedDict):
    is_live: bool
    last_stream_id: str | None


def _build_stream_view(
    stream_data: dict[str, Any], username: str, accent: int
) -> discord.ui.LayoutView:
    """Собирает карточку уведомления о начале стрима."""
    stream_url = f"https://twitch.tv/{username}"
    title = stream_data["title"] or "Стрим"
    thumbnail_url = (
        stream_data["thumbnail_url"].replace("{width}", "1280").replace("{height}", "720")
    )

    return image_card(
        media=thumbnail_url,
        accent=accent,
        text_above=[
            f"🔴 **{stream_data['user_name']}** начал(а) стрим!",
            f"### [{title}]({stream_url})",
        ],
        text_below=[
            f"**Категория:** {stream_data['game_name'] or 'Не указана'}\n"
            f"**Зрители:** {stream_data['viewer_count']}"
        ],
        links=[("Смотреть на Twitch", stream_url)],
        timeout=None,
    )


class TwitchCog(commands.Cog):
    """Проверяет подписки Twitch и отправляет уведомления о новых трансляциях."""

    def __init__(self, bot: commands.Bot) -> None:
        """Подключает клиент Twitch, если заданы оба параметра приложения."""
        self.bot = bot
        self.data_manager = TwitchDataManager()
        self.twitch_api: TwitchAPI | None = None
        self.streamers_cache: dict[str, _StreamState] = {}

        client_id = bot.settings.twitch_client_id or ""
        client_secret = bot.settings.twitch_client_secret or ""
        if client_id.strip() and client_secret.strip():
            self.twitch_api = TwitchAPI(client_id, client_secret)
        else:
            logger.warning(bot.settings.messages.errors["twitch_api_not_configured"])

        settings = get_settings()
        self.check_interval = settings.twitch.check_interval
        self.first_run = True

    async def cog_load(self) -> None:
        """Вызывается при загрузке кога.

        Инициализирует Twitch API и запускает фоновую задачу проверки статуса.
        """
        if self.twitch_api:
            try:
                await self.twitch_api.initialize()
                self.check_streams.change_interval(seconds=self.check_interval)
                self.check_streams.start()
            except (asyncio.CancelledError, Exception):
                # До завершения cog_load Discord ещё не зарегистрировал этот ког для выгрузки.
                await self.twitch_api.close()
                raise
        else:
            logger.warning(
                "Twitch API не инициализирован. Фоновая задача проверки стримов не запущена."
            )

    async def cog_unload(self) -> None:
        """Вызывается при выгрузке кога.

        Останавливает фоновую задачу проверки стримов и закрывает соединение с Twitch API.
        """
        logger.info("Выгрузка кога TwitchCog")

        if self.check_streams.is_running():
            self.check_streams.cancel()

        if self.twitch_api:
            await self.twitch_api.close()

    @tasks.loop(seconds=60)  # Интервал из настроек применяется в cog_load.
    async def check_streams(self) -> None:
        """Фоновая задача для проверки статуса стримов."""
        try:
            # Даём боту время на загрузку перед первым запросом к Twitch.
            if self.first_run:
                self.first_run = False
                settings = get_settings()
                logger.info(
                    f"Первый запуск проверки стримов, "
                    f"ожидаем {settings.twitch.startup_delay} секунд..."
                )
                await asyncio.sleep(settings.twitch.startup_delay)

            logger.debug("Начало проверки статуса стримов")

            guild = self.bot.guilds[0] if self.bot.guilds else None
            if guild is None:
                logger.error("Настроенная гильдия не найдена в кеше Discord")
                return

            streamers = await self.data_manager.get_streamers(guild.id)
            if not streamers:
                logger.debug("Нет отслеживаемых стримеров")
                return

            streamers_by_username = {
                streamer["twitch_username"]: streamer for streamer in streamers
            }

            usernames = list(streamers_by_username)
            if self.twitch_api is None:
                logger.error("Twitch API не инициализирован")
                return
            users = await self.twitch_api.get_users(usernames)

            user_ids_by_username = {}
            for user in users:
                username = user["login"].lower()
                user_ids_by_username[username] = user["id"]

                streamer = streamers_by_username.get(username)
                if streamer is not None and not streamer["twitch_id"]:
                    await self.data_manager.update_twitch_id(username, guild.id, user["id"])

            user_ids = [user["id"] for user in users]
            streams = await self.twitch_api.get_streams(user_ids)
            streams_by_user_id = {stream["user_id"]: stream for stream in streams}

            for username, streamer_info in streamers_by_username.items():
                if username not in user_ids_by_username:
                    logger.warning(f"Стример {username} не найден в Twitch API")
                    continue

                await self._sync_stream(
                    guild.id,
                    username,
                    streamer_info,
                    streams_by_user_id.get(user_ids_by_username[username]),
                )

            logger.debug("Проверка статуса стримов завершена")

        except Exception as e:
            logger.error(f"Ошибка при проверке статуса стримов: {e}", exc_info=True)

    async def _sync_stream(
        self,
        guild_id: int,
        username: str,
        subscription: dict[str, Any],
        stream: dict[str, Any] | None,
    ) -> None:
        if username not in self.streamers_cache:
            self.streamers_cache[username] = {
                "is_live": bool(subscription["is_live"]),
                "last_stream_id": subscription["last_stream_id"],
            }
        cached = self.streamers_cache[username]
        if stream is None:
            if cached["is_live"]:
                logger.info(f"Стример {username} закончил стрим")
                await self.data_manager.update_streamer_status(username, guild_id, False)
                cached["is_live"] = False
            return

        stream_id = stream["id"]
        if stream_id == cached["last_stream_id"]:
            # После краткого пропадания того же эфира повторно не уведомляем.
            if not cached["is_live"]:
                await self.data_manager.update_streamer_status(username, guild_id, True, stream_id)
            cached["is_live"] = True
            return

        logger.info(f"ОБНАРУЖЕН НОВЫЙ СТРИМ: Стример {username} начал стрим: {stream['title']}")
        channel_id = subscription["channel_id"]
        logger.info(f"Отправка уведомления о стриме {username} в канал {channel_id}")
        if await self.send_stream_notification(guild_id, channel_id, username, stream):
            await self._record_notification(username, guild_id, stream_id, cached)
        else:
            logger.warning(
                "Уведомление о стриме %s не отправлено; повторим на следующей проверке",
                username,
            )

    async def _record_notification(
        self, username: str, guild_id: int, stream_id: str, cached: _StreamState
    ) -> None:
        await self.data_manager.update_streamer_status(username, guild_id, True, stream_id)
        await self.data_manager.update_notification_time(username, guild_id, stream_id)
        cached["is_live"] = True
        cached["last_stream_id"] = stream_id

    @check_streams.before_loop
    async def before_check_streams(self) -> None:
        """Выполняется перед запуском фоновой задачи.

        Ожидает готовности бота перед началом проверки стримов,
        чтобы убедиться, что все системы инициализированы.
        """
        await self.bot.wait_until_ready()
        logger.info("Бот готов, запускаем проверку стримов")

    async def send_stream_notification(
        self, guild_id: int, channel_id: int, username: str, stream_data: dict[str, Any]
    ) -> bool:
        """Отправляет уведомление о начале стрима в указанный канал.

        Args:
            guild_id: ID сервера Discord
            channel_id: ID канала для отправки уведомления
            username: Имя пользователя Twitch
            stream_data: Данные о стриме

        Returns:
            ``True``, если сообщение подтверждённо отправлено.
        """
        try:
            logger.info(f"НАЧАЛО: Отправка уведомления о стриме {username} в канал {channel_id}")

            required_keys = ["title", "user_name", "thumbnail_url", "game_name", "viewer_count"]
            if not stream_data or not all(key in stream_data for key in required_keys):
                logger.error(
                    f"Неполные данные стрима для {username}: "
                    f"отсутствуют ключи {set(required_keys) - set(stream_data or {})}"
                )
                return False

            if not self.bot.is_ready():
                logger.error(f"Бот не готов при попытке отправить уведомление о стриме {username}")
                return False

            guild = self.bot.get_guild(guild_id)
            if guild is None:
                logger.error("Гильдия с ID %s не найдена в кеше Discord", guild_id)
                return False
            logger.info(f"Используем сервер: {guild.name} (ID: {guild.id})")

            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                logger.error(f"Не найден текстовый канал с ID {channel_id} на сервере {guild.name}")

                settings = get_settings()
                default_channel_id = settings.channels.twitch
                default_channel = guild.get_channel(default_channel_id)
                if isinstance(default_channel, discord.TextChannel):
                    logger.info(
                        f"Используем канал по умолчанию {default_channel.name} "
                        f"({default_channel_id})"
                    )
                    channel = default_channel
                else:
                    logger.error(
                        f"Канал по умолчанию {default_channel_id} не найден или не TextChannel"
                    )
                    return False

            settings = get_settings()
            accent = int(settings.twitch.embed_color.replace("#", ""), 16)

            permissions = channel.permissions_for(guild.me)
            if not permissions.send_messages:
                logger.error(
                    f"У бота нет прав на отправку сообщений в канал {channel.name} "
                    f"({channel.id}) на сервере {guild.name}"
                )
                return False

            try:
                if permissions.embed_links:
                    logger.info(f"Отправка CV2-карточки стрима в канал {channel.name}")
                    view = _build_stream_view(stream_data, username, accent)
                    message = await channel.send(view=view)
                    logger.info(f"Сообщение успешно отправлено: {message.id}")
                else:
                    logger.info(f"Отправка текстового сообщения в канал {channel.name}")
                    message = await channel.send(
                        content=(
                            f"**{stream_data['user_name']}** "
                            f"начал(а) стрим на Twitch!\n"
                            f"Название: {stream_data['title']}\n"
                            f"Ссылка: https://twitch.tv/{username}"
                        )
                    )
                    logger.info(f"Сообщение успешно отправлено: {message.id}")

                logger.info(
                    f"УСПЕХ: Отправлено уведомление о стриме {username} на сервер {guild.name} "
                    f"в канал {channel.name}"
                )
                return True
            except Exception as e:
                logger.error(
                    f"Ошибка при отправке сообщения в канал {channel.name}: {e}", exc_info=True
                )
                return False

        except discord.Forbidden:
            logger.error(
                f"Недостаточно прав для отправки уведомления в канал {channel_id} "
                f"на сервере {guild_id}"
            )
            return False
        except Exception as e:
            logger.error(f"Ошибка при отправке уведомления о стриме {username}: {e}", exc_info=True)
            return False

    @app_commands.command(
        name="twitch_add", description="Добавляет Twitch-стримера для отслеживания"
    )
    @app_commands.describe(
        twitch_username="Имя пользователя Twitch (без учета регистра)",
        channel="Канал для отправки уведомлений (по умолчанию - текущий канал)",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def twitch_add(
        self,
        interaction: discord.Interaction,
        twitch_username: str,
        channel: discord.TextChannel | None = None,
    ) -> None:
        """Добавляет Twitch-стримера для отслеживания.

        Args:
            interaction: Объект взаимодействия Discord
            twitch_username: Имя пользователя Twitch
            channel: Канал для отправки уведомлений (по умолчанию - текущий канал)
        """
        if not self.twitch_api:
            settings = get_settings()
            await safe_send_error(
                interaction, settings.messages.errors["twitch_api_not_configured"]
            )
            return

        settings = get_settings()
        default_channel_id = settings.channels.twitch
        if channel:
            notification_channel = channel
        else:
            default_channel = (
                interaction.guild.get_channel(default_channel_id) if interaction.guild else None
            )
            if isinstance(default_channel, discord.TextChannel):
                notification_channel = default_channel
                logger.info(
                    f"Используется канал по умолчанию {default_channel.name} ({default_channel_id})"
                )
            else:
                if isinstance(interaction.channel, discord.TextChannel):
                    notification_channel = interaction.channel
                else:
                    logger.warning(
                        f"Текущий канал взаимодействия не текстовый ({type(interaction.channel)}). "
                        f"Канал по умолчанию {default_channel_id} не найден/не текстовый."
                    )
                    msg = (
                        "Не удалось определить подходящий текстовый канал для уведомлений. "
                        "Укажите канал явно или убедитесь, что команда "
                        "вызывается из текстового канала."
                    )
                    await safe_send_error(interaction, msg)
                    return
                logger.warning(
                    f"Канал по умолчанию {default_channel_id} не найден или не TextChannel, "
                    f"используется текущий канал {notification_channel.name}"
                )

        user = await self.twitch_api.get_user_by_username(twitch_username)
        if not user:
            await safe_send_error(
                interaction, f"Пользователь Twitch с именем **{twitch_username}** не найден."
            )
            return

        if interaction.guild_id is None:
            await safe_send_error(interaction, "Ошибка: не удалось определить ID сервера.")
            return
        if isinstance(notification_channel, discord.TextChannel):
            channel_id = notification_channel.id
        else:
            channel_id = 0
            logger.warning(
                "Канал для уведомлений не является TextChannel, используется channel_id=0"
            )
        success = await self.data_manager.add_streamer(
            interaction.guild_id, channel_id, user["login"], user["id"]
        )

        if success:
            username = user["login"].lower()
            self.streamers_cache[username] = {"is_live": False, "last_stream_id": None}
            is_live, stream_data = await self.twitch_api.is_user_live(user["id"])
            details = ""
            if is_live and stream_data is not None:
                cached = self.streamers_cache[username]
                logger.info(f"Стример {user['login']} уже в сети, отправляем уведомление")
                sent = await self.send_stream_notification(
                    interaction.guild_id, channel_id, user["login"], stream_data
                )
                if sent:
                    await self._record_notification(
                        username, interaction.guild_id, stream_data["id"], cached
                    )
                delivery_status = (
                    "Уведомление отправлено в канал."
                    if sent
                    else "Уведомление пока не отправлено; бот повторит попытку при проверке."
                )
                details = (
                    f"\nСтример сейчас в сети! Стрим: **{stream_data['title']}**\n{delivery_status}"
                )

            mention = (
                notification_channel.mention
                if isinstance(notification_channel, discord.TextChannel)
                else str(notification_channel)
            )
            await interaction.response.send_message(
                f"Стример **{user['display_name']}** добавлен для отслеживания в канале "
                f"{mention}.{details}",
                ephemeral=True,
            )

            if interaction.guild is not None:
                logger.info(
                    f"Добавлен стример {user['login']} для сервера {interaction.guild.name}"
                )
        else:
            await safe_send_error(
                interaction,
                f"Не удалось добавить стримера **{twitch_username}**. "
                "Возможно, он уже отслеживается.",
            )

    @app_commands.command(
        name="twitch_remove", description="Удаляет Twitch-стримера из отслеживаемых"
    )
    @app_commands.describe(twitch_username="Имя пользователя Twitch (без учета регистра)")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def twitch_remove(self, interaction: discord.Interaction, twitch_username: str) -> None:
        """Удаляет Twitch-стримера из отслеживаемых.

        Args:
            interaction: Объект взаимодействия Discord
            twitch_username: Имя пользователя Twitch
        """
        if interaction.guild_id is None:
            await safe_send_error(interaction, "Ошибка: не удалось определить ID сервера.")
            return
        success = await self.data_manager.remove_streamer(interaction.guild_id, twitch_username)

        if success:
            self.streamers_cache.pop(twitch_username.lower(), None)

            await interaction.response.send_message(
                f"Стример **{twitch_username}** удален из отслеживаемых.", ephemeral=True
            )
            if interaction.guild is not None:
                logger.info(
                    f"Удален стример {twitch_username} для сервера {interaction.guild.name}"
                )
        else:
            await safe_send_error(
                interaction, f"Стример **{twitch_username}** не найден в списке отслеживаемых."
            )

    @app_commands.command(
        name="twitch_list", description="Показывает список отслеживаемых Twitch-стримеров"
    )
    async def twitch_list(self, interaction: discord.Interaction) -> None:
        """Показывает список отслеживаемых Twitch-стримеров.

        Args:
            interaction: Объект взаимодействия Discord
        """
        if interaction.guild_id is None:
            await safe_send_error(interaction, "Ошибка: не удалось определить ID сервера.")
            return
        streamers = await self.data_manager.get_streamers(interaction.guild_id)

        if not streamers:
            await interaction.response.send_message(
                "На этом сервере нет отслеживаемых Twitch-стримеров.", ephemeral=True
            )
            return

        settings = get_settings()
        embed = discord.Embed(
            title="Отслеживаемые Twitch-стримеры",
            color=int(settings.twitch.embed_color.replace("#", ""), 16),
            timestamp=datetime.datetime.now(UTC),
        )

        streamers_by_channel: dict[int, list[dict]] = {}
        for streamer in streamers:
            channel_id = streamer["channel_id"]
            if channel_id not in streamers_by_channel:
                streamers_by_channel[channel_id] = []
            streamers_by_channel[channel_id].append(streamer)

        for channel_id, channel_streamers in streamers_by_channel.items():
            channel = interaction.guild.get_channel(channel_id) if interaction.guild else None
            channel_name = (
                channel.mention
                if isinstance(channel, discord.TextChannel)
                else f"Канал {channel_id} (не найден)"
            )

            streamers_list = []
            for streamer in channel_streamers:
                username = streamer["twitch_username"]
                status = "🔴 В сети" if streamer["is_live"] else "⚫ Не в сети"
                streamers_list.append(f"[{username}](https://twitch.tv/{username}) - {status}")

            # Оставляем запас до ограничения Discord на размер поля.
            chunk: list[str] = []
            chunk_len = 0
            for entry in streamers_list:
                settings = get_settings()
                if chunk_len + len(entry) + 1 > settings.limits.twitch_streamers_chunk:
                    embed.add_field(
                        name=f"Канал: {channel_name}", value="\n".join(chunk), inline=False
                    )
                    chunk = []
                    chunk_len = 0
                chunk.append(entry)
                chunk_len += len(entry) + 1
            if chunk:
                embed.add_field(name=f"Канал: {channel_name}", value="\n".join(chunk), inline=False)
            if not streamers_list:
                embed.add_field(name=f"Канал: {channel_name}", value="Нет стримеров", inline=False)

        embed.set_footer(text=f"Всего отслеживается {len(streamers)} стримеров")

        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        """Делегирует ошибки app_commands единому обработчику (унифицированный embed)."""
        await handle_app_command_error(interaction, error)


async def setup(bot: commands.Bot) -> None:
    """Добавляет ког TwitchCog к боту.

    Args:
        bot: Экземпляр бота discord.ext.commands.Bot.
    """
    await bot.add_cog(TwitchCog(bot))
    logger.info("Ког TwitchCog успешно загружен.")
