"""Выпуск PD Room Replay 2026. Только утверждённые адресаты и проверенные ссылки."""

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import aiohttp
import discord

from utils.wrapped.delivery import PreparedWrapped, WrappedPeriod

ROOT = Path("data/replay/2026")
PERSONAL = "https://pdroom.ru/wrapped/2026"
SERVER = PERSONAL + "/server"
STATUS = "https://pdroom.ru/api/v1/replay/2026"


@dataclass(frozen=True)
class Replay:
    """Единый снимок рассылки, проверенный до первой попытки отправки."""

    release: str
    announcement: str
    direct: dict[int, str]
    public_image: bytes
    private_image: bytes

    def prepare(self, recipient_id: int = 0) -> PreparedWrapped:
        """Собирает Components V2 с именем вложения из журнала доставки."""
        personal = recipient_id != 0
        text = self.direct[recipient_id] if personal else self.announcement
        period = WrappedPeriod(kind="personal" if personal else "yearly", year=2026)
        gallery: discord.ui.MediaGallery = discord.ui.MediaGallery().add_item(
            media="attachment://" + period.filename(recipient_id),
            description="pd room · твой 2026" if personal else "PD Room Replay 2026",
        )
        buttons: discord.ui.ActionRow = discord.ui.ActionRow()
        if not personal:
            buttons.add_item(discord.ui.Button(label="Итоги сервера", url=SERVER))
        buttons.add_item(
            discord.ui.Button(label="открыть мои итоги" if personal else "Мои итоги", url=PERSONAL)
        )
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(
            discord.ui.Container(
                gallery,
                discord.ui.TextDisplay(text),
                discord.ui.Separator(),
                buttons,
                accent_colour=0xD2FF3F,
            )
        )
        return PreparedWrapped(self.private_image if personal else self.public_image, None, view)


def _read(root: Path) -> Replay:
    data = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    release = data.pop("release")
    pages_id = data.pop("pages_id")
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    campaign_id = hashlib.sha256(payload).hexdigest()
    if hashlib.sha256((pages_id + campaign_id).encode()).hexdigest() != release:
        raise ValueError("Нарушена целостность рассылки Replay")
    direct = data["direct"]
    if (
        data["year"] != 2026
        or not re.fullmatch(r"[a-f0-9]{64}", pages_id)
        or not isinstance(direct, dict)
        or len(direct) != 35
        or any(not re.fullmatch(r"[1-9][0-9]{16,19}", uid) for uid in direct)
        or any(
            not isinstance(text, str) or not text.strip() or len(text) > 4000
            for text in [data["announcement"], *direct.values()]
        )
    ):
        raise ValueError("Повреждён выпуск Replay")

    def image(name: str) -> bytes:
        content = (root / name).read_bytes()
        if (
            not content.startswith(b"\x89PNG\r\n\x1a\n")
            or len(content) > 8_000_000
            or hashlib.sha256(content).hexdigest() != data["images"][name]
        ):
            raise ValueError("Повреждён баннер Replay")
        return content

    return Replay(
        release,
        data["announcement"],
        {int(uid): text for uid, text in direct.items()},
        image("announce.png"),
        image("personal.png"),
    )


async def released_replay() -> Replay:
    """Не расходует попытки доставки до готовности того же выпуска на сайте."""
    if datetime.now(UTC) < datetime(2026, 12, 30, 17, tzinfo=UTC):
        raise RuntimeError("Время публикации Replay ещё не наступило")
    replay = await asyncio.to_thread(_read, ROOT)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as client:
        async with client.get(STATUS, allow_redirects=False) as response:
            if response.status != 200 or (await response.json()).get("release") != replay.release:
                raise RuntimeError("Выпуск Replay на сайте не подтверждён")
    return replay
