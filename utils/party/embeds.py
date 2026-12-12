"""Общая карточка сбора для канала и личных приглашений."""

from __future__ import annotations

from collections.abc import Callable

import discord

from utils.party.manager import Party, PartyPhase
from utils.time_utils import MOSCOW_TZ
from utils.ui import colors

MemberResolver = Callable[[int], discord.Member | discord.User | None]


def _roster_blocks(
    party: Party,
    resolver: MemberResolver,
    initiator_emoji: str,
    *,
    in_check: bool,
) -> list[str]:
    """Показывает основу даже при пустом списке, остальные секции — по наличию."""
    if in_check:
        sections = [
            ("✅ Подтвердили", party.confirmed),
            ("⏳ Ждём подтверждения", party.pending_confirm),
            ("🪑 Резерв", party.bench),
            ("🛑 Не подтвердили", party.not_confirmed),
        ]
    else:
        sections = [("✅ Готовы", party.ready), ("🪑 Начинка", party.bench)]
    sections.append(("❌ Не пойдут", party.declined))

    blocks = []
    for index, (title, user_ids) in enumerate(sections):
        if index and not user_ids:
            continue
        count = f"{len(user_ids)}/{party.count}" if index == 0 else str(len(user_ids))
        lines = [f"**{title} ({count})**"]
        if not user_ids:
            lines.append("_никого_")
        for uid in user_ids:
            member = resolver(uid)
            mention = member.mention if member is not None else f"<@{uid}>"
            marker = initiator_emoji if uid == party.initiator_id else "•"
            lines.append(f"{marker} {mention}")
        blocks.append("\n".join(lines))
    return blocks


def build_party_container(
    party: Party,
    *,
    role_name: str,
    initiator: discord.Member | discord.User | None,
    member_resolver: MemberResolver,
    initiator_emoji: str,
    finalized: bool = False,
    jump_url: str | None = None,
) -> discord.ui.Container:
    """Собирает карточку для публичного сообщения или личного приглашения.

    Args:
        party: Текущее состояние пати.
        role_name: Название роли для заголовка без упоминания.
        initiator: Инициатор сбора для подписи и аватара.
        member_resolver: Поиск участника по ID для упоминаний.
        initiator_emoji: Эмодзи рядом с инициатором (по умолчанию корона).
        finalized: Если True — нейтральный акцент и пометка «Сбор закрыт».
        jump_url: Ссылка из заголовка приглашения на публичное сообщение.

    Returns:
        Контейнер без кнопок. Кнопки приглашения добавляются отдельно.
    """
    in_check = party.phase is PartyPhase.READY_CHECK and not finalized

    if finalized:
        title_prefix = "Сбор закрыт"
        accent: discord.Colour = colors.NEUTRAL
    elif in_check:
        title_prefix = "Чек готовности"
        accent = colors.WARNING
    else:
        title_prefix = "Сбор пати"
        accent = colors.SUCCESS
    title_text = f"{title_prefix}: {role_name}"
    heading = f"## [{title_text}]({jump_url})" if jump_url else f"## {title_text}"

    container: discord.ui.Container = discord.ui.Container(accent_colour=accent)

    avatar = getattr(initiator, "display_avatar", None) if initiator is not None else None
    if avatar is not None:
        container.add_item(discord.ui.Section(heading, accessory=discord.ui.Thumbnail(avatar.url)))
    else:
        container.add_item(discord.ui.TextDisplay(heading))

    description_parts: list[str] = []
    if party.comment:
        description_parts.append(f"**Комментарий:** {party.comment}")
    if in_check:
        description_parts.append("Все из основы — жмите **«Подтверждаю»**!")
    description_parts.append(
        "**Завершение:** после набора и подтверждения состава"
        if party.finish_when_full
        else "**Запись открыта до начала игры**"
    )
    deadline_unix = int(party.deadline.timestamp())
    start_moscow = party.deadline.astimezone(MOSCOW_TZ)
    description_parts.append(
        f"**Играем:** {start_moscow:%d.%m в %H:%M} МСК · <t:{deadline_unix}:R>"
    )
    container.add_item(discord.ui.TextDisplay("\n".join(description_parts)))

    container.add_item(discord.ui.Separator())

    for block in _roster_blocks(party, member_resolver, initiator_emoji, in_check=in_check):
        container.add_item(discord.ui.TextDisplay(block))

    if party.image_url:
        container.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(media=party.image_url)))

    if initiator is not None:
        container.add_item(discord.ui.TextDisplay(f"-# Собирает: {initiator.display_name}"))

    return container


def party_card_view(container: discord.ui.Container) -> discord.ui.LayoutView:
    """Оборачивает контейнер в неинтерактивный ``LayoutView`` (публичное сообщение, финал)."""
    view: discord.ui.LayoutView = discord.ui.LayoutView(timeout=None)
    view.add_item(container)
    return view
