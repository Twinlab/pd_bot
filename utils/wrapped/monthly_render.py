"""Общий холст, шрифты и расчёт динамики для карточек Wrapped."""

import unicodedata
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from pathlib import Path

from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw, ImageFont

FONTS = Path(__file__).parent / "assets/fonts"
INK = "#101010"
PAPER = "#FFFFFF"
WIDTH = 1200
LIMIT = 2**63 - 1


@dataclass(frozen=True)
class _Metric:
    """Значение хранится в исходных единицах, время — в секундах."""

    label: str
    current: int | None
    previous: int | None
    time: bool = False
    comparison_ready: bool = False


def _valid(value: int | None) -> None:
    if value is not None and (type(value) is not int or not 0 <= value <= LIMIT):
        raise ValueError("Ожидается неотрицательное целое число в пределах SQLite INTEGER")


@lru_cache(maxsize=1)
def _supported_characters() -> set[int]:
    with TTFont(FONTS / "Montserrat-Medium.ttf") as font:
        mapping = font.getBestCmap()
        if mapping is None:
            raise ValueError("Шрифт Montserrat не содержит таблицы символов Unicode")
        return set(mapping)


def _clean(text: str) -> str:
    text = "".join(c if unicodedata.category(c)[0] != "C" else " " for c in text)
    supported = _supported_characters()
    text = "".join(c if ord(c) in supported or c.isspace() else f"[U+{ord(c):04X}]" for c in text)
    return " ".join(text.split()) or "Без имени"


def _number(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def _change(metric: _Metric) -> str:
    _valid(metric.current)
    _valid(metric.previous)
    if metric.current is None:
        return "Данные недоступны"
    if not metric.comparison_ready or metric.previous is None:
        return "Нет сравнения"
    current, previous = metric.current, metric.previous
    if previous == 0:
        return "Ранее — 0" if current else "Без изменений"
    if current == previous:
        return "0%"
    delta = Decimal(current - previous) * 100 / Decimal(previous)
    if abs(delta) < Decimal("0.1"):
        return "Рост < 0,1%" if delta > 0 else "Снижение < 0,1%"
    rounded = delta.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return f"{rounded:+,f}%".replace(",", " ").replace(".", ",").replace("-", "−")


@lru_cache(maxsize=256)
def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / f"Montserrat-{'Bold' if bold else 'Medium'}.ttf"), size)


def _fit(
    text: str, width: int, size: int, minimum: int = 20, truncate: bool = False, bold: bool = False
) -> tuple[str, ImageFont.FreeTypeFont]:
    text = _clean(text)
    while size > minimum and _font(size, bold).getlength(text) > width:
        size -= 1
    font = _font(size, bold)
    if font.getlength(text) <= width:
        return text, font
    if not truncate:
        raise ValueError(f"Значение не помещается в отведённую область: {text}")
    while text and font.getlength(text + "…") > width:
        text = text[:-1]
    return text.rstrip() + "…", font


@dataclass
class _Canvas:
    """Холст проверяет границы всех текстовых областей."""

    height: int
    image: Image.Image = field(init=False)
    draw: ImageDraw.ImageDraw = field(init=False)
    boxes: list[tuple[int, int, int, int]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.image = Image.new("RGB", (WIDTH, self.height), INK)
        self.draw = ImageDraw.Draw(self.image)

    def text(
        self,
        x: int,
        y: int,
        text: str,
        width: int,
        size: int = 24,
        color: str = PAPER,
        bold: bool = False,
        truncate: bool = False,
        minimum: int = 20,
        right: bool = False,
    ) -> None:
        """Вписывает текст в заданную ширину без пересечения соседних колонок."""
        text, font = _fit(text, width, size, minimum, truncate, bold)
        bbox = self.draw.textbbox((0, 0), text, font=font)
        actual_width = int(bbox[2] - bbox[0])
        actual_height = int(bbox[3] - bbox[1])
        if right:
            x += width - actual_width
        if x < 0 or x + actual_width > WIDTH or y + actual_height > self.height:
            raise ValueError("Текст выходит за границы изображения")
        self.draw.text((x - bbox[0], y - bbox[1]), text, font=font, fill=color)
        self.boxes.append((x, y, x + actual_width, y + actual_height))
