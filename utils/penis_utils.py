"""Случайный результат и карточка команды /penis."""

import asyncio
import logging
import math
import random
import time
from copy import deepcopy
from dataclasses import replace
from weakref import WeakValueDictionary

import discord
from discord.ext import commands

from config.settings import PenisConfig, PenisLengthBucket
from utils.activity.helpers import is_application
from utils.error_handler import safe_send_error
from utils.penis_events import Player, Room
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


def _result(mention: str, label: str, art: str, note: str | None = None) -> str:
    # Цифровые пробелы сохраняют отступы рисунка без блока кода.
    drawing = art.replace(" ", "\u2007")
    text = f"{mention}　**{label}**\n{drawing}"
    return f"{text}\n{note}" if note else text


def build_penis_card(
    *,
    mention: str,
    art: str,
    length: int | None,
    is_self: bool = True,
    label: str | None = None,
    note: str | None = None,
    footer: str | None = None,
) -> discord.Embed:
    """Собирает классический эмбед с отдельным полем длины."""
    intro = f"{mention}, твой пенис" if is_self else f"Пенис {mention}"
    drawing = art.replace(" ", "\u2007")
    description = f"{intro}\n{drawing}"
    if note:
        description += f"\n{note}"
    embed = discord.Embed(
        title="Измеритель пениса",
        description=description,
        color=_color_for_length(length) if length is not None else discord.Color.gold(),
    )
    embed.add_field(name="Длина", value=label or f"{length} см", inline=True)
    if footer:
        embed.set_footer(text=footer)
    return embed


_stats = PenisStats()
_rng = random.Random()
_players: dict[int, Player] = {}
_rooms: dict[int, Room] = {}
_locks: WeakValueDictionary[tuple[str, int], asyncio.Lock] = WeakValueDictionary()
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
            ["vertical", "meter", "micro", "infinity", "overflow"],
            weights=[74, 10, 10, 5, 1],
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
    "micro": ("·", "0,000001 см"),
    "infinity": ("8=====================...", "∞ см"),
    "overflow": ("8▓▒░██▓▒░▓██▒░▓█▓░▒█D", "−2 147 483 648 см"),
}


def _card(
    user: discord.abc.User,
    roll: Roll,
    cfg: PenisConfig,
    *,
    is_self: bool = True,
    hide: bool = False,
    note: str | None = None,
    attempts: int = 0,
    final: bool = False,
) -> discord.Embed:
    if roll.before_cut is not None:
        if final:
            art, label = "8========", "8 см"
        else:
            art, label = _shape(roll.before_cut, "normal"), f"{roll.before_cut} см"
    elif roll.length is None:
        art, label = _ANOMALIES[roll.kind]
    else:
        art = _shape(roll.length, roll.kind)
        label = f"{roll.length} см"
    if not note and roll.nuance and not hide:
        note = cfg.cheek_text if roll.nuance == "cheek" else cfg.nuance_text
    return build_penis_card(
        mention=user.mention,
        art=art,
        length=roll.length,
        is_self=is_self,
        label=label,
        note=note,
        footer=f"попытка №{attempts}" if attempts >= 5 else None,
    )


async def _ping(ctx: commands.Context, user: discord.abc.User) -> None:
    latency = ctx.bot.latency
    if not math.isfinite(latency) or latency < 0:
        await safe_send_error(ctx, "Пинг пока неизвестен. Попробуй через пару секунд.")
        return
    ms = round(latency * 1000)
    n = round(ms / 10)
    art = _shape(n, "normal") if n <= 30 else "8" + "=" * 30 + "…D"
    label = f"{ms / 10:.1f}".replace(".", ",") + " см"
    embed = build_penis_card(
        mention=user.mention, art=art, length=n, is_self=False, label=label, footer=f"Пинг: {ms} мс"
    )
    await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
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
        note = None
        if r.nuance:
            note = cfg.cheek_text if r.nuance == "cheek" else cfg.nuance_text
        rows.append(_result(f"{medal}<@{uid}>", f"{r.length} см", _shape(r.length, "normal"), note))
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
        box.add_item(discord.ui.TextDisplay(f"🔊 **{plain_label(name)}** · {len(rolls)} чел."))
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
    _prune(now)
    shared = len(rolls) > 1 and _rng.random() < cfg.collective_chance
    size = _pick_length(cfg.length_buckets) if shared else None
    for uid, result in rolls.items():
        state = _players.get(uid)
        if state and state.until > now:
            rolls[uid] = state.apply(result, now, _rng)
        elif size is not None and result.length is not None:
            rolls[uid] = Roll(size, events=("shared",))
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


def _prune(now: float) -> None:
    for cid, room in list(_rooms.items()):
        room.expire(now)
        if not room.links and not room.chain:
            del _rooms[cid]
    for uid, player in list(_players.items()):
        keep_until = max(player.until, player.immunity, (player.last or 0) + 1800)
        if player.effect == "dry":
            keep_until = max(keep_until, player.until + 86400)
        if now >= keep_until:
            del _players[uid]


async def _linked_note(
    ctx: commands.Context, uid: int, roll: Roll, room: Room
) -> tuple[str, str] | None:
    if roll.length is None or roll.events or roll.kind in {"cut", "regrown", "shrinking"}:
        return None
    source = room.links.pop(roll.length, None)
    if source is None:
        return None
    # Из удалённой карточки не восстанавливаем даже подпись.
    if ctx.interaction:
        await ctx.defer()
    try:
        original = await ctx.channel.fetch_message(source.message)
    except discord.HTTPException:
        return None
    if uid == source.uid:
        label = "достал"
    elif source.kind == "cheek":
        label = "ты знаешь у кого он за щекой"
    else:
        label = "ты знаешь в чьей он жопе"
    return f"[{label}]({original.jump_url})", "retrieved" if uid == source.uid else "linked"


def _event_note(roll: Roll, author: int) -> str | None:
    if "finish_cheek" in roll.events:
        return "ты раздал всем в рот"
    if "finish_back" in roll.events:
        return "ты раздал всем в жопу"
    if "return" in roll.events:
        where = "за щекой" if roll.nuance == "cheek" else "в жопе"
        return f"...но есть нюанс, это у <@{author}> {where}"
    if roll.kind == "regrown":
        return "отрос"
    return None


async def _single(ctx: commands.Context, user: discord.abc.User, cfg: PenisConfig) -> None:
    uid = user.id
    own = uid == ctx.author.id
    cid = ctx.channel.id
    # Фиксируем изменения только после отправки. Два параллельных замера
    # не могут завершить одну цепочку или использовать одну ссылку дважды.
    async with (
        _locks.setdefault(("room", cid), asyncio.Lock()),
        _locks.setdefault(("user", uid), asyncio.Lock()),
    ):
        now = time.monotonic()
        _prune(now)
        room = deepcopy(_rooms.get(cid, Room()))
        player = deepcopy(_players.get(uid, Player()))
        base = _roll(cfg, uid)
        roll = player.own(base, now, cfg, _rng) if own else player.apply(base, now, _rng)
        if own and not player.effect and roll.kind != "regrown":
            roll = room.infect(uid, roll)
        elif not own and roll.nuance and not player.effect and _rng.random() < cfg.return_chance:
            roll = replace(roll, events=("return",))

        note = _event_note(roll, ctx.author.id)
        if own and note is None and not player.effect:
            linked = await _linked_note(ctx, uid, roll, room)
            if linked:
                note, event = linked
                roll = replace(roll, nuance=None, events=(event,))
        attempts = player.attempts if own else 0
        delay = bool(roll.nuance and note is None and random.random() < cfg.delayed_chance)
        message = None
        if roll.kind in {"forced", "missing", "dry"}:
            await ctx.send(cfg.not_found_text)
        elif roll.kind == "dried":
            phrase = "а где" if "vanish" in roll.events else "у тебя хуй отсох"
            if "overload" in roll.events:
                phrase = "не выдержал нагрузки"
            await ctx.send(
                f"{user.mention}, {phrase}", allowed_mentions=discord.AllowedMentions.none()
            )
        else:
            embed = _card(user, roll, cfg, is_self=own, hide=delay, note=note, attempts=attempts)
            message = await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        if own and roll.kind != "forced":
            _players[uid] = player
        if roll.nuance and note is None and not delay and message is not None:
            room.remember(
                uid, roll, message.id, time.monotonic(), cfg, _rng, natural=not player.effect
            )
        _rooms[cid] = room
    if ctx.guild is not None:
        await _stats.record(ctx.author.id, {uid: roll})
    if message is None or not (delay or roll.before_cut is not None):
        return
    try:
        if roll.before_cut is not None:
            await asyncio.sleep(2)
            await message.edit(
                embed=build_penis_card(
                    mention=user.mention,
                    is_self=own,
                    length=roll.before_cut,
                    art="8========✂️" + "=" * (roll.before_cut - 8) + "D",
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await asyncio.sleep(2)
        else:
            await asyncio.sleep(random.uniform(3, 5))
        async with _locks.setdefault(("room", cid), asyncio.Lock()):
            await message.edit(
                embed=_card(user, roll, cfg, is_self=own, note=note, attempts=attempts, final=True),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if delay:
                now = time.monotonic()
                _prune(now)
                _rooms.setdefault(cid, Room()).remember(
                    uid, roll, message.id, now, cfg, _rng, natural=not player.effect
                )
    except discord.HTTPException:
        logger.debug("Не удалось обновить карточку замера")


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

    await _single(ctx, user, cfg)
