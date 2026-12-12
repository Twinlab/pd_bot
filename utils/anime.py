"""Правила поиска и отбора постов Danbooru и Safebooru."""

import random
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from config.settings import AnimeConfig

DANBOORU_POST_URL = "https://danbooru.donmai.us/posts/{post_id}"
SAFEBOORU_URL = "https://safebooru.org/index.php"
IMAGE_EXTENSIONS = frozenset({"jpg", "jpeg", "png", "gif", "webp"})


class AnimePost(NamedTuple):
    """Данные поста для карточки и журнала незавершённых публикаций."""

    url: str
    post_id: int
    score: int
    rating: str
    source: str
    artists: str
    characters: str
    fallback_url: str = ""

    @property
    def post_url(self) -> str:
        """Возвращает ссылку на пост с учётом пространства идентификаторов источника."""
        if self.post_id < 0:
            return f"{SAFEBOORU_URL}?page=post&s=view&id={-self.post_id}"
        return DANBOORU_POST_URL.format(post_id=self.post_id)


def _format_tag_names(tag_string: str) -> str:
    return ", ".join(name.replace("_", " ") for name in tag_string.split())


def danbooru_tags(
    config: AnimeConfig, *, rating: str, tag: str | None, use_extra: bool
) -> tuple[list[str], bool]:
    """Возвращает теги запроса и признак проверки базового тега в ответе."""
    franchise = tag
    if franchise is None and use_extra and config.extra_tags:
        if random.random() < config.extra_tag_chance:
            franchise = random.choice(config.extra_tags)

    # В лимит двух обычных тегов входит сортировка. Для франшизы проверяем
    # базовый тег уже в ответе, а для популярного базового тега используем rank.
    if franchise is not None:
        return [
            franchise,
            "order:random",
            f"rating:{rating}",
            f"score:>={config.min_score}",
        ], True
    base = random.choice(config.base_tags) if config.base_tags else "1girl"
    return [base, "order:rank", f"rating:{rating}"], False


def parse_danbooru_posts(
    data: list[Any],
    config: AnimeConfig,
    rating: str,
    *,
    require_girl: bool,
    apply_excluded: bool = True,
) -> list[AnimePost]:
    """Проверяет рейтинг, качество и теги. Ручной поиск отключает фильтры автопостов."""
    excluded = set(config.excluded_tags) if apply_excluded else set()
    base_tags = set(config.base_tags)
    min_score = config.min_score
    result: list[AnimePost] = []

    for post in data:
        if not isinstance(post, dict):
            continue
        post_id = post.get("id")
        if post_id is None:
            continue
        if (post.get("file_ext") or "").lower() not in IMAGE_EXTENSIONS:
            continue
        url = post.get("file_url") or post.get("large_file_url")
        if not url:
            continue
        if post.get("rating") != rating:
            continue
        score = int(post.get("score") or 0)
        if score < min_score:
            continue
        tag_set = set((post.get("tag_string") or "").split())
        if tag_set & excluded:
            continue
        if require_girl and not (tag_set & base_tags):
            continue

        result.append(
            AnimePost(
                url=str(url),
                post_id=int(post_id),
                score=score,
                rating=str(post.get("rating") or ""),
                source=str(post.get("source") or ""),
                artists=_format_tag_names(post.get("tag_string_artist") or ""),
                characters=_format_tag_names(post.get("tag_string_character") or ""),
                fallback_url=str(post.get("large_file_url") or ""),
            )
        )

    return result


def parse_safebooru_posts(
    rows: list[Any], *, search: str, min_score: int, excluded: set[str]
) -> list[AnimePost]:
    """Отбирает безопасные посты резервного источника с прямой ссылкой на картинку."""
    candidates: list[AnimePost] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("rating") not in {"safe", "general"}:
            continue
        tags = set(str(row.get("tags", "")).split())
        if search not in tags or tags & excluded:
            continue
        url = str(row.get("file_url") or "")
        try:
            score = int(row.get("score") or 0)
            ident = int(row["id"])
        except (KeyError, TypeError, ValueError):
            continue
        if ident <= 0 or score < min_score:
            continue
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.netloc != "safebooru.org"
            or parsed.path.rsplit(".", 1)[-1].lower() not in IMAGE_EXTENSIONS
        ):
            continue
        # В общем кэше и журнале положительные ID принадлежат Danbooru.
        candidates.append(
            AnimePost(
                url=url,
                post_id=-ident,
                score=score,
                rating="g",
                source=str(row.get("source") or ""),
                artists="",
                characters="",
                fallback_url=str(row.get("sample_url") or ""),
            )
        )
    return candidates
