"""Публикация аниме-артов с Danbooru и резервного Safebooru вручную и по расписанию."""

import asyncio
import json
import logging
import random
import re
from base64 import b64encode
from collections import deque
from datetime import UTC, datetime, time
from io import BytesIO
from pathlib import Path
from time import time as unix_now
from typing import Any, Literal
from urllib.parse import urlsplit

import aiohttp
import discord
from discord.ext import commands, tasks

from config import BotSettings, get_settings
from utils.anime import (
    SAFEBOORU_URL,
    AnimePost,
    danbooru_tags,
    parse_danbooru_posts,
    parse_safebooru_posts,
)
from utils.error_handler import command_error_handler, safe_send, safe_send_error
from utils.models import AnimeCache
from utils.scheduled_delivery import ScheduledDelivery
from utils.ui import image_card

logger: logging.Logger = logging.getLogger("bot.cogs.anime")

DANBOORU_API_URL = "https://danbooru.donmai.us/posts.json"
USER_AGENT = "pd_bot/1.0"
MAX_IMAGE_BYTES = 25 * 1024 * 1024
IMAGE_CONTENT_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}

MAX_RETRIES = 5
RATING_LABELS: dict[str, str] = {
    "g": "general",
    "s": "sensitive",
    "q": "questionable",
    "e": "explicit",
}


def _needs_safebooru(status: int) -> bool:
    return status in {0, 403, 429} or status >= 500


def _build_post_view(post: AnimePost, color: discord.Color, *, media: str) -> discord.ui.LayoutView:
    """Собирает карточку со ссылкой на исходный пост и прикреплённым изображением."""
    source_url = post.post_url
    title = (
        post.characters[:256]
        if post.characters
        else ("Открыть на Safebooru" if post.post_id < 0 else "Открыть на Danbooru")
    )
    rating_label = RATING_LABELS.get(post.rating, post.rating or "—")

    meta_lines: list[str] = []
    if post.artists:
        meta_lines.append(f"**Художник:** {post.artists[:1000]}")
    meta_lines.append(f"-# score: {post.score} · rating: {rating_label}")

    return image_card(
        media=media,
        accent=color,
        text_above=[f"### [{title}]({source_url})"],
        text_below=["\n".join(meta_lines)],
        timeout=None,
    )


class AnimeCog(commands.Cog):
    """Ког для публикации SFW аниме-изображений с Danbooru.

    Автоматически (по расписанию) и вручную публикует случайные изображения
    в заданный канал. Качество фильтруется по ``score``, рейтинг и теги — через
    ``config/bot_settings.yaml`` (секция ``anime``).
    """

    def __init__(self, bot: commands.Bot) -> None:
        """Настраивает расписание. Задачи стартуют после готовности Discord."""
        self.bot: commands.Bot = bot
        self._session: aiohttp.ClientSession | None = None
        settings = get_settings()
        self.channel_id: int | None = settings.channels.anime
        self.cache_size: int = settings.anime.cache_size
        self.schedule_enabled: bool = settings.anime.schedule.enabled
        self.post_cache: deque[int] = deque(maxlen=self.cache_size)
        self._cache_loaded: bool = False
        self._post_lock = asyncio.Lock()
        self._last_api_status = 200
        self.delivery = ScheduledDelivery(Path("data/anime_delivery.json"))

        if not self.channel_id:
            logger.error("Канал для публикации аниме не настроен или не найден.")
            return

        self._morning_time = time(
            hour=settings.anime.schedule.morning_hour,
            minute=settings.anime.schedule.morning_minute,
            tzinfo=UTC,
        )
        self._evening_time = time(
            hour=settings.anime.schedule.evening_hour,
            minute=settings.anime.schedule.evening_minute,
            tzinfo=UTC,
        )

        self.morning_post.change_interval(time=self._morning_time)
        self.evening_post.change_interval(time=self._evening_time)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Запускает ежедневные публикации после готовности Discord-клиента."""
        if not self.channel_id or not self.schedule_enabled:
            return

        if not self.retry_scheduled.is_running():
            self.retry_scheduled.start()

        scheduled_posts = (
            ("morning_post", self.morning_post, self._morning_time),
            ("evening_post", self.evening_post, self._evening_time),
        )
        for task_name, scheduled_post, scheduled_time in scheduled_posts:
            if scheduled_post.is_running():
                continue
            scheduled_post.start()
            logger.info(
                "Задача %s публикации аниме запущена; расписание: %s.",
                task_name,
                scheduled_time.strftime("%H:%M %Z"),
            )

    def _get_session(self) -> aiohttp.ClientSession:
        """Возвращает переиспользуемую aiohttp-сессию с User-Agent для Danbooru."""
        if self._session is None or self._session.closed:
            user_id = get_settings().danbooru_user_id
            identity = f"user #{user_id}; " if user_id is not None else ""
            self._session = aiohttp.ClientSession(
                headers={
                    "User-Agent": f"{USER_AGENT} ({identity}https://github.com/Twinlab/pd_bot)"
                },
                timeout=aiohttp.ClientTimeout(total=20, connect=10),
            )
        return self._session

    async def _load_cache_from_db(self) -> None:
        """Загружает кеш из базы данных при первом использовании."""
        if self._cache_loaded:
            return

        try:
            last_items = await AnimeCache.all().order_by("-added_at").limit(self.cache_size)
            sorted_items = sorted(last_items, key=lambda x: x.added_at)

            for item in sorted_items:
                self.post_cache.append(item.post_id)

            self._cache_loaded = True
            logger.info(f"Кеш аниме загружен из БД: {len(sorted_items)} элементов")
        except Exception as e:
            logger.error(f"Ошибка при загрузке кеша из БД: {e}", exc_info=True)
            self._cache_loaded = True

    async def cog_unload(self) -> None:
        """Вызывается при выгрузке кога, останавливает задачи и закрывает сессию."""
        logger.info("Остановка задач публикации аниме...")
        self.retry_scheduled.cancel()
        if self.morning_post.is_running():
            self.morning_post.cancel()
        if self.evening_post.is_running():
            self.evening_post.cancel()
        if self._session and not self._session.closed:
            await self._session.close()

    async def get_anime_image(
        self, *, rating: str | None = None, tag: str | None = None
    ) -> AnimePost | None:
        """Выбирает свежий пост с учётом ручного тега и переопределения рейтинга."""
        await self._load_cache_from_db()

        settings = get_settings()

        if tag is not None:
            return await self._search_by_explicit_tag(settings, rating=rating, tag=tag)

        # Вторая серия попыток использует только базовый тег. Рейтинг
        # выбирается заново для каждой попытки, если не задан вручную.
        for use_extra in (True, False):
            mode = "основной запрос" if use_extra else "fallback: базовый тег, order:rank"
            for attempt in range(1, MAX_RETRIES + 1):
                logger.info("Попытка %s/%s (%s)...", attempt, MAX_RETRIES, mode)
                posts = await self._fetch_danbooru_posts(
                    settings,
                    rating=self._pick_rating(settings, rating),
                    tag=None,
                    use_extra=use_extra,
                )
                if _needs_safebooru(self._last_api_status):
                    return await self._safebooru(settings, rating, None)
                if self._last_api_status == 401:
                    return None
                candidate = self._pick_fresh(posts)
                if candidate:
                    if use_extra:
                        logger.info(
                            "Найден новый пост (ID: %s, score: %s)",
                            candidate.post_id,
                            candidate.score,
                        )
                    else:
                        logger.info("Найден новый пост в fallback (ID: %s)", candidate.post_id)
                    return candidate

        logger.error("Не удалось найти новый подходящий пост после всех попыток.")
        return None

    @staticmethod
    def _pick_rating(settings: BotSettings, override: str | None) -> str:
        """Возвращает рейтинг: явный override или случайный из ``settings.anime.ratings``."""
        if override:
            return override
        ratings = settings.anime.ratings or ["s"]
        return str(random.choice(ratings))

    def _pick_fresh(self, posts: list[AnimePost]) -> AnimePost | None:
        """Выбирает случайный пост, которого ещё нет в кеше."""
        candidates = [p for p in posts if p.post_id not in self.post_cache]
        return random.choice(candidates) if candidates else None

    async def _fetch_danbooru_posts(
        self, settings: BotSettings, *, rating: str, tag: str | None, use_extra: bool
    ) -> list[AnimePost]:
        """При HTTP 500 повторяет тот же запрос с сортировкой по дате."""
        search_tags, require_girl = danbooru_tags(
            settings.anime, rating=rating, tag=tag, use_extra=use_extra
        )
        limit = str(settings.anime.limit)
        status, data = await self._request_danbooru(
            settings, {"tags": " ".join(search_tags), "limit": limit}
        )
        if status == 500:
            latest_tags = [
                "order:id_desc" if item.startswith("order:") else item for item in search_tags
            ]
            status, data = await self._request_danbooru(
                settings, {"tags": " ".join(latest_tags), "limit": limit}
            )
        if status != 200:
            return []
        return parse_danbooru_posts(data, settings.anime, rating, require_girl=require_girl)

    async def _request_danbooru(
        self, settings: BotSettings, params: dict[str, str]
    ) -> tuple[int, list[Any]]:
        """Выполняет GET к Danbooru и возвращает ``(http_status, сырые посты)``.

        При не-200 (или сетевой ошибке — тогда status=0) список пустой. Логин/ключ
        подставляются автоматически, если заданы в настройках.
        """
        self._last_api_status = 0
        if bool(settings.danbooru_login) != bool(settings.danbooru_api_key):
            logger.error("Для Danbooru нужны оба поля: DANBOORU_LOGIN и DANBOORU_API_KEY")
            self._last_api_status = 401
            return 401, []
        headers = {}
        if settings.danbooru_login and settings.danbooru_api_key:
            credentials = f"{settings.danbooru_login}:{settings.danbooru_api_key}".encode()
            headers["Authorization"] = "Basic " + b64encode(credentials).decode("ascii")

        session = self._get_session()
        try:
            async with session.get(DANBOORU_API_URL, params=params, headers=headers) as response:
                self._last_api_status = response.status
                if response.status != 200:
                    logger.warning(
                        "Danbooru: HTTP %s, авторизация=%s, Cloudflare challenge=%s",
                        response.status,
                        bool(settings.danbooru_login and settings.danbooru_api_key),
                        response.headers.get("cf-mitigated") == "challenge",
                    )
                    return response.status, []
                data = await response.json()
        except Exception as e:
            self._last_api_status = 0
            logger.warning("Сбой запроса к Danbooru: %s", type(e).__name__)
            return 0, []

        if not isinstance(data, list):
            logger.debug("Ответ Danbooru не является списком постов")
            return 200, []
        return 200, data

    async def _search_by_explicit_tag(
        self, settings: BotSettings, *, rating: str | None, tag: str
    ) -> AnimePost | None:
        """Для ручного тега сохраняет выбранный рейтинг при переходе к последним постам."""
        chosen_rating = self._pick_rating(settings, rating)
        score_filter = f"score:>={settings.anime.min_score}"
        limit = str(settings.anime.limit)

        order = "order:random"
        page = 1
        for attempt in range(MAX_RETRIES):
            logger.info(f"Попытка {attempt + 1}/{MAX_RETRIES} (ручной тег '{tag}')...")
            params = {
                "tags": f"{tag} {order} rating:{chosen_rating} {score_filter}",
                "limit": limit,
            }
            if order == "order:id_desc":
                params["page"] = str(page)
            status, data = await self._request_danbooru(settings, params)
            if status == 500 and order == "order:random":
                logger.info("Случайный поиск Danbooru недоступен; переходим к последним постам.")
                order = "order:id_desc"
                continue
            if _needs_safebooru(status):
                return await self._safebooru(settings, rating, tag)
            if status != 200:
                break
            posts = parse_danbooru_posts(
                data, settings.anime, chosen_rating, require_girl=False, apply_excluded=False
            )

            candidate = self._pick_fresh(posts)
            if candidate:
                logger.info(
                    f"Найден пост по тегу '{tag}' (ID: {candidate.post_id}, score: {candidate.score})"
                )
                return candidate
            if order == "order:id_desc":
                if not data:
                    break
                page += 1

        logger.error(f"Не удалось найти подходящий пост по тегу '{tag}'.")
        return None

    async def _safebooru(
        self, settings: BotSettings, rating: str | None, tag: str | None
    ) -> AnimePost | None:
        """Ищет safe-арт на резервном источнике после сбоя основного API."""
        if (rating is not None and rating != "g") or (
            rating is None and "g" not in settings.anime.ratings
        ):
            return None
        bases = list(settings.anime.base_tags or ["1girl"])
        random.shuffle(bases)
        searches = [tag] if tag is not None else bases
        params = {
            "page": "dapi",
            "s": "post",
            "q": "index",
            "json": "1",
            "limit": str(min(100, settings.anime.limit)),
        }
        excluded = set(settings.anime.excluded_tags) if tag is None else set()
        try:
            for search in searches:
                params["tags"] = f"{search} rating:safe sort:score:desc"
                for page in range(3):
                    async with self._get_session().get(
                        SAFEBOORU_URL, params={**params, "pid": str(page)}, allow_redirects=False
                    ) as response:
                        if response.status != 200:
                            logger.warning("Safebooru: HTTP %s", response.status)
                            return None
                        rows = await response.json()
                    if not isinstance(rows, list) or not rows:
                        break
                    candidates = parse_safebooru_posts(
                        rows, search=search, min_score=settings.anime.min_score, excluded=excluded
                    )
                    candidate = self._pick_fresh(candidates)
                    if candidate:
                        logger.info("Резерв Safebooru: выбран пост %s", -candidate.post_id)
                        return candidate
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            logger.warning("Сбой Safebooru: %s", type(exc).__name__)
        return None

    async def _download_image(self, post: AnimePost, *, max_bytes: int) -> discord.File:
        """Использует уменьшенную копию Danbooru, если оригинал не подходит для вложения."""
        try:
            return await self._download_image_url(post.post_id, post.url, max_bytes=max_bytes)
        except ValueError:
            if not post.fallback_url or post.fallback_url == post.url:
                raise
            return await self._download_image_url(
                post.post_id, post.fallback_url, max_bytes=max_bytes
            )

    async def _download_image_url(
        self, post_id: int, image_url: str, *, max_bytes: int
    ) -> discord.File:
        """Загружает картинку без API-ключа, ограничивая размер и проверяя тип ответа."""
        url = urlsplit(image_url)
        allowed = (
            url.netloc == "safebooru.org"
            if post_id < 0
            else (url.hostname or "").endswith(".donmai.us")
        )
        if url.scheme != "https" or not allowed:
            raise ValueError("Картинка должна находиться на HTTPS-сервере источника")
        limit = min(max_bytes, MAX_IMAGE_BYTES)
        async with self._get_session().get(image_url, allow_redirects=False) as response:
            if response.status != 200:
                raise RuntimeError(f"Загрузка картинки Danbooru: HTTP {response.status}")
            extension = IMAGE_CONTENT_TYPES.get(response.content_type)
            if extension is None:
                raise ValueError("Danbooru вернул неподдерживаемый тип изображения")
            if response.content_length is not None and response.content_length > limit:
                raise ValueError("Картинка превышает лимит размера вложения")
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                if len(data) + len(chunk) > limit:
                    raise ValueError("Картинка превышает лимит размера вложения")
                data.extend(chunk)
        if not data:
            raise ValueError("Danbooru вернул пустое изображение")
        provider = "safebooru" if post_id < 0 else "danbooru"
        return discord.File(BytesIO(data), filename=f"{provider}-{abs(post_id)}.{extension}")

    async def _send_post(self, channel: discord.TextChannel, post: AnimePost) -> discord.Message:
        """Прикладывает файл: внешний адрес Danbooru может быть недоступен прокси Discord."""
        image = await self._download_image(post, max_bytes=channel.guild.filesize_limit)
        try:
            view = _build_post_view(
                post,
                get_settings().get_discord_color("default"),
                media=f"attachment://{image.filename}",
            )
            return await channel.send(
                view=view, file=image, allowed_mentions=discord.AllowedMentions.none()
            )
        finally:
            image.close()
            image.fp.close()

    async def post_anime_image(self, *, rating: str | None = None, tag: str | None = None) -> bool:
        """Получает и публикует пост в настроенный канал.

        Args:
            rating: Переопределение рейтинга для этой публикации.
            tag: Переопределение содержательного тега.

        Returns:
            ``True`` при успешной публикации, иначе ``False``.
        """
        async with self._post_lock:
            return await self._post_anime_image(rating=rating, tag=tag)

    async def _post_anime_image(self, *, rating: str | None, tag: str | None) -> bool:
        """Выбирает и публикует пост под общей блокировкой ручных и фоновых запросов."""
        try:
            if not await self._check_channel_exists():
                return False

            channel = self.bot.get_channel(self.channel_id)
            if not isinstance(channel, discord.TextChannel):
                logger.error(
                    "Канал %s не найден или не является текстовым на момент публикации.",
                    self.channel_id,
                )
                return False

            post = await self.get_anime_image(rating=rating, tag=tag)
            if not post:
                logger.error("Не удалось получить новый пост для публикации")
                return False

            await self._send_post(channel, post)
            self.post_cache.append(post.post_id)
            try:
                await AnimeCache.create(post_id=post.post_id, added_at=int(unix_now()))
            except Exception as e:
                logger.error(f"Ошибка при сохранении поста {post.post_id} в БД: {e}", exc_info=True)

            logger.info(
                "Пост опубликован в #%s | ID %s | score=%s rating=%s | "
                "художник=%s | персонажи=%s | источник=%s | post=%s | кэш=%s/%s",
                channel.name,
                post.post_id,
                post.score,
                post.rating,
                post.artists or "—",
                post.characters or "—",
                post.source or "—",
                post.post_url,
                len(self.post_cache),
                self.cache_size,
            )
            return True

        except Exception as e:
            logger.error(f"Ошибка в post_anime_image: {e}", exc_info=True)
            return False

    async def _deliver_scheduled(self, slot: str) -> None:
        async with self._post_lock:
            channel = self.bot.get_channel(self.channel_id)
            if not isinstance(channel, discord.TextChannel) or self.bot.user is None:
                return

            async def prepare() -> list[dict[str, Any]]:
                post = await self.get_anime_image()
                if post is None:
                    raise RuntimeError(
                        "Источник не вернул подходящий арт; слот остаётся неотправленным"
                    )
                return [post._asdict()]

            async def send(part: dict[str, Any]) -> discord.Message:
                post = AnimePost(**part)
                return await self._send_post(channel, post)

            def matches(part: dict[str, Any], message: discord.Message) -> bool:
                source = AnimePost(**part).post_url
                components = json.dumps([component.to_dict() for component in message.components])
                return (
                    re.search(re.escape(source) + r"(?!\d)", components + message.content)
                    is not None
                )

            parts = await self.delivery.deliver(
                slot,
                channel=channel,
                bot_id=self.bot.user.id,
                prepare=prepare,
                send=send,
                matches=matches,
            )
            if parts:
                post_id = parts[0]["post_id"]
                if post_id not in self.post_cache:
                    await AnimeCache.get_or_create(
                        post_id=post_id, defaults={"added_at": int(unix_now())}
                    )
                    self.post_cache.append(post_id)

    @tasks.loop(minutes=5)
    async def retry_scheduled(self) -> None:
        """Догоняет слоты текущего дня после сбоя; первый запуск не повторяет старые арты."""
        if not self.schedule_enabled:
            return
        try:
            activated = await self.delivery.activation_time()
            now = datetime.now(UTC)
            for name, clock in (("morning", self._morning_time), ("evening", self._evening_time)):
                due = datetime.combine(now.date(), clock)
                if activated <= due <= now:
                    try:
                        await self._deliver_scheduled(f"{now.date()}:{name}")
                    except Exception:
                        logger.exception("Аниме-слот %s не доставлен; повтор через 5 минут", name)
        except Exception:
            logger.exception("Не удалось прочитать журнал расписания аниме")

    @retry_scheduled.before_loop
    async def before_retry_scheduled(self) -> None:
        """Ожидает подключения к Discord перед проверкой истории и расписания."""
        await self.bot.wait_until_ready()

    @tasks.loop(time=time(hour=10, minute=0, tzinfo=UTC))
    async def morning_post(self) -> None:
        """Ежедневная утренняя публикация."""
        logger.info("Запуск утренней публикации аниме...")
        await self.retry_scheduled()

    @tasks.loop(time=time(hour=18, minute=0, tzinfo=UTC))
    async def evening_post(self) -> None:
        """Ежедневная вечерняя публикация."""
        logger.info("Запуск вечерней публикации аниме...")
        await self.retry_scheduled()

    @morning_post.before_loop
    async def before_morning_post(self) -> None:
        """Ожидает готовности бота перед первым запуском утренней задачи."""
        await self.bot.wait_until_ready()
        logger.info("Задача morning_post готова к запуску.")

    @evening_post.before_loop
    async def before_evening_post(self) -> None:
        """Ожидает готовности бота перед первым запуском вечерней задачи."""
        await self.bot.wait_until_ready()
        logger.info("Задача evening_post готова к запуску.")

    @morning_post.error
    async def on_morning_post_error(self, error: BaseException) -> None:
        """Логирует остановку утренней задачи публикации."""
        logger.error(
            "Утренняя задача публикации аниме остановлена: %s",
            error,
            exc_info=(type(error), error, error.__traceback__),
        )

    @evening_post.error
    async def on_evening_post_error(self, error: BaseException) -> None:
        """Логирует остановку вечерней задачи публикации."""
        logger.error(
            "Вечерняя задача публикации аниме остановлена: %s",
            error,
            exc_info=(type(error), error, error.__traceback__),
        )

    @commands.hybrid_command(description="Опубликовать случайное аниме-изображение сейчас")
    @discord.app_commands.describe(
        rating="Рейтинг: g (general), s (sensitive), q (questionable), e (explicit)",
        tag="Конкретный тег Danbooru (например, genshin_impact)",
    )
    @discord.app_commands.default_permissions(administrator=True)
    @discord.app_commands.guild_only()
    @commands.has_permissions(administrator=True)
    @command_error_handler
    async def post_anime(
        self,
        ctx: commands.Context,
        rating: Literal["g", "s", "q", "e"] | None = None,
        tag: str | None = None,
    ) -> None:
        """Ручная публикация поста с возможностью выбрать рейтинг и тег.

        Доступно администраторам. Публикует в настроенный канал.

        Args:
            ctx: Контекст команды.
            rating: Рейтинг публикации. По умолчанию — из конфига.
            tag: Конкретный тег Danbooru для поиска.
        """
        # Поиск арта может занять больше трёх секунд, отведённых на первый ответ Discord.
        await ctx.defer(ephemeral=True)

        settings = get_settings()
        if not await self._check_channel_exists():
            await safe_send_error(ctx, settings.messages.errors["anime_channel_not_configured"])
            return

        success = await self.post_anime_image(rating=rating, tag=tag)

        if success:
            channel = self.bot.get_channel(self.channel_id)
            channel_label = channel.name if isinstance(channel, discord.TextChannel) else "?"
            await safe_send(
                ctx,
                f"Аниме-изображение успешно опубликовано в канале #{channel_label}!",
                ephemeral=True,
            )
        else:
            server_error = "Danbooru сейчас отвечает с ошибкой сервера. Попробуй позже."
            source_errors = {
                401: "Danbooru отклонил авторизацию. Нужно проверить логин и API-ключ.",
                403: "Danbooru сейчас не даёт боту доступ к картинкам (HTTP 403). Попробуй позже.",
                429: "Danbooru ограничил частоту запросов. Попробуй немного позже.",
                500: server_error,
                502: server_error,
                503: server_error,
            }
            await safe_send_error(
                ctx,
                source_errors.get(
                    self._last_api_status,
                    "Не удалось опубликовать аниме-изображение. Проверьте логи для подробностей.",
                ),
            )

    async def _check_channel_exists(self) -> bool:
        """Проверяет доступность настроенного канала публикации."""
        if not self.channel_id:
            logger.error("ID канала для публикации аниме не настроен.")
            return False

        channel = self.bot.get_channel(self.channel_id)
        if not channel:
            logger.error(f"Канал с ID {self.channel_id} не найден")
            return False

        return True


async def setup(bot: commands.Bot) -> None:
    """Регистрирует ког публикации аниме."""
    await bot.add_cog(AnimeCog(bot))
    logger.info("Ког AnimeCog успешно загружен.")
