"""Случайный результат и карточка команды /penis."""

import asyncio
import logging
import math
import random
import time

import discord
from discord.ext import commands

from config.settings import PenisConfig, PenisLengthBucket
from utils.activity.helpers import is_application
from utils.error_handler import safe_send_error
from utils.penis_stats import PenisStats, Roll, group_winners
from utils.room import plain_label, public_voice

logger = logging.getLogger("bot.utils.penis_utils")


def _color_for_length(length: int) -> discord.Color:
    """Возвращает акцент карточки в зависимости от длины."""
    if length >= 15:
        return discord.Color.green()
    if length >= 10:
        return discord.Color.gold()
    return discord.Color.red()


def _pick_length(buckets: list[PenisLengthBucket]) -> int:
    """Выбирает корзину пропорционально весам и берёт случайную длину внутри неё."""
    bucket = random.choices(buckets, weights=[b.weight for b in buckets], k=1)[0]
    return random.randint(bucket.min_length, bucket.max_length)


def _build_description(
    *,
    user: discord.abc.User,
    is_self: bool,
    representation: str,
    nuance_text: str | None,
) -> str:
    """Собирает текст карточки, опционально дописывая «нюанс» с новой строки."""
    if is_self:
        base = f"{user.mention}, твой пенис\n{representation}"
    else:
        base = f"Пенис {user.mention}\n{representation}"
    if nuance_text:
        return f"{base}\n{nuance_text}"
    return base


def build_penis_card(
    *, description: str, length: int | None, label: str | None = None
) -> discord.ui.LayoutView:
    """Собирает карточку с описанием и длиной в сантиметрах."""
    container: discord.ui.Container = discord.ui.Container(
        accent_colour=_color_for_length(length) if length is not None else discord.Color.gold()
    )
    container.add_item(discord.ui.TextDisplay("## Измеритель пениса"))
    container.add_item(discord.ui.TextDisplay(description))
    label = label or f"{length} см"
    container.add_item(discord.ui.TextDisplay(f"-# Длина: {label}"))
    view: discord.ui.LayoutView = discord.ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


_stats = PenisStats()
_group_until: dict[int, float] = {}


# Обычные мутации не меняют выпавшее число сантиметров.
def _mutation(length: int) -> str:
    choices = ["reverse", "double"]
    if length >= 4:
        choices.extend(("broken", "wireless", "tape", "wavy"))
    if length >= 8:
        choices.extend(("elbow", "snake", "boomerang", "fork"))
    return random.choice(choices)


def _roll(cfg: PenisConfig, uid: int, *, group: bool = False) -> Roll:
    if uid in cfg.not_found_user_ids:
        return Roll(None, "forced")
    event = random.randrange(100)
    if event < cfg.missing_percent:
        return Roll(None, "missing")
    event -= cfg.missing_percent
    if not group and event < cfg.anomaly_percent:
        kind = random.choices(
            ["vertical", "meter", "biblical", "micro", "infinity", "overflow"],
            weights=[69, 10, 5, 10, 5, 1],
            k=1,
        )[0]
        return Roll(None, kind)
    n = _pick_length(cfg.length_buckets)
    kind = "normal"
    if not group and event < cfg.anomaly_percent + cfg.mutation_percent:
        kind = _mutation(n)
    nuance = random.choice(("back", "cheek")) if random.random() < cfg.nuance_chance else None
    return Roll(n, kind, nuance)


def _shape(n: int, kind: str) -> str:
    shaft = "=" * n
    base = f"8{shaft}D"
    left, right = shaft[: n // 2], shaft[n // 2 :]
    match kind:
        case "reverse":
            return f"D{shaft}8"
        case "double":
            return f"{base}\n{base}"
        case "broken":
            return f"8{left}   {right}  D"
        case "wireless":
            return f"8{left} ))) ((( {right}D"
        case "tape":
            return f"8{left}////{right}D"
        case "wavy":
            return "8" + ("=~" * n)[:n] + "D"
        case "elbow":
            pad = " " * (n - 2)
            return f"8{shaft[:-3]}╗\n{pad}║\n{pad}║\n{pad}D"
        case "snake":
            bar = "=" * (n // 3)
            return f"8{bar}╗\n╔{bar}╝\n╚{bar}D"
        case "boomerang":
            return f"8{left}╗\n{' ' * (len(left) + 1)}║\nD{left}╝"
        case "fork":
            pad = " " * (len(left) + 2)
            return f"{pad}{right}D\n8{left}<\n{pad}{right}D"
        case _:
            return base


_ANOMALIES = {
    "vertical": (" D\n" + " ║\n" * 8 + " 8", "8 см"),
    "meter": (
        " ███\n█   █\n█   █╔════════════════╗\n ███ ║                ╠═╗\n"
        " ███ ║                ╠═╝\n█   █╚════════════════╝\n█   █\n ███",
        "100 см",
    ),
    "biblical": (
        "      D\n  D   ║   D\n   ╲  ║  ╱\nD═════8═════D\n   ╱  ║  ╲\n  D   ║   D\n      D",
        "неизмерима",
    ),
    "micro": ("·", "0,000001 см"),
    "infinity": ("8=====================...", "∞ см"),
    "overflow": ("8▓▒░██▓▒░▓██▒░▓█▓░▒█D", "−2 147 483 648 см"),
}


def _card(
    ctx: commands.Context,
    user: discord.abc.User,
    roll: Roll,
    cfg: PenisConfig,
    *,
    hide: bool = False,
) -> discord.ui.LayoutView:
    if roll.length is None:
        art, label = _ANOMALIES[roll.kind]
    else:
        art = _shape(roll.length, roll.kind)
        label = f"{roll.length} см"
    if roll.kind != "normal":
        art = f"```\n{art}\n```"
    nuance = None
    if roll.nuance and not hide:
        nuance = cfg.cheek_text if roll.nuance == "cheek" else cfg.nuance_text
    description = _build_description(
        user=user, is_self=user == ctx.author, representation=art, nuance_text=nuance
    )
    return build_penis_card(description=description, length=roll.length, label=label)


async def _ping(ctx: commands.Context, user: discord.abc.User) -> None:
    latency = ctx.bot.latency
    if not math.isfinite(latency) or latency < 0:
        await safe_send_error(ctx, "Пинг пока неизвестен. Попробуй через пару секунд.")
        return
    ms = round(latency * 1000)
    n = round(ms / 10)
    art = _shape(n, "normal") if n <= 30 else "8" + "=" * 30 + "…D"
    label = f"{ms / 10:.1f}".replace(".", ",") + f" см · Пинг: {ms} мс"
    view = build_penis_card(description=f"Пенис {user.mention}\n{art}", length=n, label=label)
    await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())
    if ctx.guild is not None:
        await _stats.record(ctx.author.id, {})


def _group_cards(
    name: str, rolls: dict[int, Roll], cfg: PenisConfig
) -> list[discord.ui.LayoutView]:
    valid = [r.length for r in rolls.values() if r.length is not None]
    winners = group_winners(rolls)
    rows = []
    for uid, r in sorted(
        rolls.items(),
        key=lambda pair: pair[1].length if pair[1].length is not None else -1,
        reverse=True,
    ):
        if r.length is None:
            rows.append(f"<@{uid}> — не обнаружен")
            continue
        medal = "🥇 " if uid in winners else ""
        row = f"{medal}<@{uid}> · {r.length} см · `{_shape(r.length, 'normal')}`"
        if r.nuance:
            row += "\n" + (cfg.cheek_text if r.nuance == "cheek" else cfg.nuance_text)
        rows.append(row)
    if valid:
        avg = f"{sum(valid) / len(valid):.1f}".removesuffix(".0").replace(".", ",")
        footer = f"Средний: {avg} см · Суммарный: {sum(valid)} см"
    else:
        footer = cfg.not_found_text

    pages = [""]
    for row in rows:
        if len(pages[-1]) + len(row) > 3200:
            pages.append("")
        pages[-1] += row + "\n"
    views = []
    for i, body in enumerate(pages, 1):
        box: discord.ui.Container = discord.ui.Container(accent_colour=discord.Color.blurple())
        box.add_item(discord.ui.TextDisplay(f"## Измеритель пениса\n🔊 {plain_label(name)}"))
        box.add_item(discord.ui.TextDisplay(body.rstrip()))
        if i == len(pages):
            box.add_item(discord.ui.TextDisplay(f"-# {footer}"))
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(box)
        views.append(view)
    return views


async def _group(ctx: commands.Context, channel: discord.VoiceChannel, cfg: PenisConfig) -> None:
    if not public_voice(channel, channel.guild):
        await safe_send_error(ctx, "В закрытом или AFK-канале общий замер недоступен.")
        return
    now = time.monotonic()
    for cid, until in tuple(_group_until.items()):
        if until <= now:
            del _group_until[cid]
    if channel.id in _group_until:
        remaining = math.ceil(_group_until[channel.id] - now)
        await safe_send_error(ctx, f"Повторный замер войса через {remaining} сек.")
        return
    rolls = {m.id: _roll(cfg, m.id, group=True) for m in channel.members if not is_application(m)}
    if not rolls:
        await safe_send_error(ctx, "В этом войсе некого измерять.")
        return
    deadline = now + cfg.group_cooldown
    _group_until[channel.id] = deadline
    sent = False
    try:
        for view in _group_cards(channel.name, rolls, cfg):
            await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())
            sent = True
    finally:
        if not sent and _group_until.get(channel.id) == deadline:
            _group_until.pop(channel.id, None)
    await _stats.record(ctx.author.id, rolls, group=True)


async def measure_penis(ctx: commands.Context, target_user: discord.Member | None = None) -> None:
    """Измеряет участника, а при выборе бота — его пинг или весь войс автора."""
    from config.settings import get_settings

    cfg = get_settings().fun.penis
    user = target_user or ctx.author
    if target_user is not None and ctx.bot.user and target_user.id == ctx.bot.user.id:
        voice = getattr(ctx.author, "voice", None)
        if voice is None or voice.channel is None:
            await _ping(ctx, user)
        elif isinstance(voice.channel, discord.VoiceChannel):
            await _group(ctx, voice.channel, cfg)
        else:
            await safe_send_error(ctx, "Для общего замера нужен обычный войс.")
        return

    roll = _roll(cfg, user.id)
    delayed = bool(roll.nuance and random.random() < cfg.delayed_chance)
    message = None
    if roll.kind in {"forced", "missing"}:
        await ctx.send(cfg.not_found_text)
    else:
        message = await ctx.send(view=_card(ctx, user, roll, cfg, hide=delayed))
    if ctx.guild is not None:
        await _stats.record(ctx.author.id, {user.id: roll})
    if delayed and message is not None:
        await asyncio.sleep(random.uniform(3, 5))
        try:
            await message.edit(
                view=_card(ctx, user, roll, cfg), allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            logger.debug("Не удалось добавить отложенный нюанс")
