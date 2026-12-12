"""Плеер Wavelink с общей панелью управления и проверкой прав заказчика.

Lavalink передаёт ID заказчика вместе с треком через ``userData``.
В Wavelink это поле доступно как ``track.extras.requester_id``.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import aiohttp
import discord
import wavelink

from .config import logger

if TYPE_CHECKING:
    from discord.ext import commands
    from discord.types.voice import GuildVoiceState as GuildVoiceStatePayload
    from discord.types.voice import VoiceServerUpdate as VoiceServerUpdatePayload

    from .ui import NowPlayingView

_node_task: asyncio.Task[None] | None = None


class MusicPlayer(wavelink.Player):
    """Хранит канал и сообщение плеера для обновления одной панели при смене трека."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        """Создаёт плеер без привязки к сообщению."""
        super().__init__(*args, **kwargs)
        self.text_channel: discord.TextChannel | discord.Thread | None = None
        self.now_playing_message: discord.Message | None = None
        self.now_playing_view: NowPlayingView | None = None
        self.now_playing_lock = asyncio.Lock()

    async def on_voice_state_update(self, data: GuildVoiceStatePayload, /) -> None:
        """Завершает подключение к голосовому каналу при любом порядке событий Discord."""
        await super().on_voice_state_update(data)

        voice = self._voice_state["voice"]
        logger.info(
            "Получен VOICE_STATE_UPDATE (channel=%s, session=%s, server=%s).",
            bool(data["channel_id"]),
            bool(voice.get("session_id")),
            bool(voice.get("token") and voice.get("endpoint")),
        )
        handshake_ready = bool(
            data["channel_id"]
            and voice.get("session_id")
            and voice.get("token")
            and voice.get("endpoint")
        )
        if not handshake_ready or self._connection_event.is_set():
            return

        # Discord не гарантирует порядок VOICE_STATE_UPDATE и VOICE_SERVER_UPDATE.
        # Wavelink 3.5.2 повторяет dispatch только для server-события, поэтому при
        # обратном порядке исходный connect ждёт до ChannelTimeoutException.
        logger.info(
            "Discord Voice handshake собран после VOICE_STATE_UPDATE; "
            "повторно передаём credentials в Lavalink."
        )
        await self._dispatch_voice_update()

    async def on_voice_server_update(self, data: VoiceServerUpdatePayload, /) -> None:
        """Отмечает получение параметров голосового сервера, не раскрывая их значения."""
        logger.info(
            "Получен VOICE_SERVER_UPDATE (endpoint=%s, token_present=%s, state=%s).",
            bool(data.get("endpoint")),
            bool(data.get("token")),
            bool(self._voice_state["voice"].get("session_id")),
        )
        await super().on_voice_server_update(data)

    @staticmethod
    def assign_requester(track: wavelink.Playable, user: discord.Member) -> None:
        """Сохраняет ID заказчика, не затрагивая остальные поля ``track.extras``."""
        existing: dict[str, object] = dict(vars(track.extras)) if track.extras is not None else {}
        existing["requester_id"] = user.id
        track.extras = existing

    @staticmethod
    def get_requester_id(track: wavelink.Playable | None) -> int | None:
        """Читает ID заказчика из ``ExtrasNamespace`` или словаря, если он задан."""
        if track is None:
            return None
        extras = track.extras
        if extras is None:
            return None
        if isinstance(extras, dict):
            requester = extras.get("requester_id")
        else:
            requester = getattr(extras, "requester_id", None)
        if requester is None:
            return None
        try:
            return int(requester)
        except (TypeError, ValueError):
            return None

    def can_control(
        self,
        member: discord.Member,
        *,
        admin_only: bool = False,
    ) -> bool:
        """Проверяет право управления треком.

        Администратор управляет любым треком. Заказчик управляет своим,
        если действие не помечено ``admin_only``.
        """
        if member.guild_permissions.administrator:
            return True
        if admin_only:
            return False
        return self.get_requester_id(self.current) == member.id


async def setup_node(bot: commands.Bot) -> None:
    """Подключает Lavalink в фоне, если нода ещё не зарегистрирована.

    Ожидание ``Pool.connect`` при загрузке кога задержало бы запуск всего бота
    на время повторных попыток подключения к недоступной ноде.
    """
    global _node_task
    while _node_task is not None and not _node_task.done():
        if not _node_task.cancelling():
            logger.info("Подключение к Lavalink уже запущено.")
            return
        await close_nodes()

    settings = getattr(bot, "settings", None)
    if settings is None:
        from config import get_settings

        settings = get_settings()

    cfg = settings.music.lavalink
    if cfg.identifier in wavelink.Pool.nodes:
        logger.info("Lavalink-нода %s уже зарегистрирована, пропускаем connect.", cfg.identifier)
        return

    scheme = "https" if cfg.secure else "http"
    uri = f"{scheme}://{cfg.host}:{cfg.port}"

    async def run_node() -> None:
        # Wavelink 3.5.2 закрывает WebSocket, но не HTTP-сессию. Она нужна и после
        # возврата Pool.connect, поэтому владеем ей до отмены задачи в close_nodes.
        try:
            async with aiohttp.ClientSession() as session:
                node = wavelink.Node(
                    identifier=cfg.identifier,
                    uri=uri,
                    password=cfg.password,
                    session=session,
                    inactive_player_timeout=settings.music.voice.inactive_timeout,
                    client=bot,
                )
                try:
                    logger.info("Подключение к Lavalink-ноде %s (%s)...", cfg.identifier, uri)
                    nodes = await wavelink.Pool.connect(nodes=[node], client=bot)
                    if nodes.get(node.identifier) is node:
                        await asyncio.Future[None]()
                finally:
                    # При неудачном подключении в пуле уже может быть чужая нода с тем же ID.
                    await node.close(eject=wavelink.Pool.nodes.get(node.identifier) is node)
        except Exception:
            logger.exception("Ошибка при работе с Lavalink-нодой %s", cfg.identifier)

    _node_task = asyncio.create_task(run_node(), name="wavelink-node")


async def close_nodes() -> None:
    """Останавливает подключение и освобождает ноду для следующей загрузки кога."""
    global _node_task
    task = _node_task
    if task is None:
        return
    if not task.done():
        if not task.cancelling():
            task.cancel()
        # При таймауте выгрузки кога main повторно ждёт ту же очистку, не прерывая её.
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))
    if _node_task is task:
        _node_task = None
        logger.info("Lavalink-ноды закрыты.")
