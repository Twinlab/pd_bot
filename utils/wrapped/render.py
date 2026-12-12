"""Публичные функции рендера wrapped-карточек."""

from collections.abc import Callable
from io import BytesIO

from PIL import Image, ImageOps, UnidentifiedImageError

from .builder import PersonalWrapped, ServerWrapped
from .cards import _personal, _server
from .monthly_render import _Canvas

Avatars = dict[int, bytes] | None


def _decode_avatars(avatars: dict[int, bytes]) -> dict[int, Image.Image]:
    result = {}
    for user_id, raw in avatars.items():
        try:
            with Image.open(BytesIO(raw)) as source:
                result[user_id] = ImageOps.exif_transpose(source).convert("RGB")
        except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
            # Неудачная загрузка аватара не должна отменять готовый отчёт.
            continue
    return result


def _png(canvas: _Canvas) -> bytes:
    output = BytesIO()
    canvas.image.save(output, format="PNG", optimize=True)
    return output.getvalue()


def render_server_card(
    summary: ServerWrapped, names: Callable[[int], str], avatars: Avatars = None
) -> bytes:
    """Возвращает серверный wrapped в PNG.

    Args:
        summary: Сводка за месяц или год.
        names: Отображаемые имена участников по ID.
        avatars: Загруженные изображения аватаров по ID.
    """
    ids = {row.user_id for row in [*summary.top_messages, *summary.top_voice]}
    ids.update(n.user_id for n in summary.nominations if n.user_id is not None)
    return _png(_server(summary, {uid: names(uid) for uid in ids}, _decode_avatars(avatars or {})))


def render_personal_card(
    personal: PersonalWrapped, name: str, avatar: bytes | None = None
) -> bytes:
    """Возвращает личный годовой wrapped в PNG.

    Args:
        personal: Годовая статистика участника.
        name: Отображаемое имя.
        avatar: Загруженный аватар; при отсутствии используется инициал.
    """
    avatars = _decode_avatars({personal.user_id: avatar} if avatar else {})
    return _png(_personal(personal, name, avatars))
