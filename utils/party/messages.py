"""Карточки сборов, поиск отправленных приглашений и уведомления Discord."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import discord

from config import get_settings
from utils.party.embeds import MemberResolver, build_party_container, party_card_view
from utils.party.manager import Party, PartyPhase
from utils.party.views import PartyConfirmView, PartyView
from utils.ui import colors

if TYPE_CHECKING:
    from cogs.party import PartyCog
    from config.settings import PartyConfig

logger = logging.getLogger("bot.cogs.party")


def _public_url(party: Party) -> str:
    return (
        f"https://discord.com/channels/{party.guild_id}/{party.channel_id}"
        f"/{party.public_message_id}"
    )


def build_placeholder(role_name: str) -> discord.ui.LayoutView:
    """Собирает временную карточку до получения ID публичного сообщения."""
    container: discord.ui.Container = discord.ui.Container(accent_colour=colors.SUCCESS)
    container.add_item(discord.ui.TextDisplay(f"## Сбор пати: {role_name}"))
    container.add_item(discord.ui.TextDisplay("Готовлю сбор…"))
    return party_card_view(container)


def build_final_notice(party: Party, role_name: str, config: PartyConfig) -> str:
    """Выбирает шаблон и адресатов финала для обычного сбора и проверки готовности."""
    # Для старых сборов после проверки участвуют только подтвердившие место.
    roster = party.confirmed if party.ready_check_started else party.ready
    if len(roster) >= party.count:
        template = config.finished_message_template
    elif party.ready_check_started and roster:
        template = config.partial_finished_message
    else:
        template = config.empty_finished_message
    return template.format(
        ready_pings=" ".join(f"<@{uid}>" for uid in roster),
        role=role_name,
        comment=party.comment,
    )


class PartyMessages:
    """Обновляет сообщения Discord, оставляя изменения состояния и запись снимков когу."""

    def __init__(self, cog: PartyCog) -> None:
        self.cog = cog

    def _member_resolver(self, guild: discord.Guild | None) -> MemberResolver:
        def resolve(user_id: int) -> discord.Member | discord.User | None:
            if guild is not None:
                member = guild.get_member(user_id)
                if member is not None:
                    return member
            return self.cog.bot.get_user(user_id)

        return resolve

    def container(self, party: Party, *, finalized: bool | None = None) -> discord.ui.Container:
        """Готовит содержимое опубликованной карточки сбора."""
        settings = get_settings()
        guild = self.cog.bot.get_guild(party.guild_id)
        role = guild.get_role(party.role_id) if guild else None
        resolve = self._member_resolver(guild)
        initiator = resolve(party.initiator_id)
        return build_party_container(
            party,
            role_name=role.name if role else f"роль #{party.role_id}",
            initiator=initiator,
            member_resolver=resolve,
            initiator_emoji=settings.party.initiator_emoji,
            finalized=party.finalized if finalized is None else finalized,
            jump_url=_public_url(party),
        )

    def card_view(self, party: Party, *, finalized: bool | None = None) -> discord.ui.LayoutView:
        """Создаёт карточку сбора без кнопок."""
        return party_card_view(self.container(party, finalized=finalized))

    def preview_container(
        self,
        *,
        role: discord.Role | None,
        initiator: discord.Member,
        starts_at: datetime,
        count: int,
        comment: str,
        image_url: str | None,
    ) -> discord.ui.Container:
        """Готовит предпросмотр сбора без ссылки на ещё не созданное сообщение."""
        now = datetime.now(UTC)
        preview_party = Party(
            id="preview",
            guild_id=initiator.guild.id,
            channel_id=0,
            public_message_id=0,
            role_id=role.id if role else 0,
            initiator_id=initiator.id,
            count=count,
            comment=comment,
            created_at=now,
            deadline=starts_at,
            image_url=image_url,
            finish_when_full=False,
            joined_order=[initiator.id],
        )
        settings = get_settings()
        container = build_party_container(
            preview_party,
            role_name=role.name if role else "роль",
            initiator=initiator,
            member_resolver=self._member_resolver(initiator.guild),
            initiator_emoji=settings.party.initiator_emoji,
            finalized=False,
            jump_url=None,
        )
        container.add_item(discord.ui.TextDisplay("-# Так будет выглядеть сбор"))
        return container

    async def fetch_public(self, party: Party, *, use_cache: bool = True) -> discord.Message | None:
        """Находит опубликованную карточку, если тип канала поддерживает сборы."""
        bot = self.cog.bot
        channel = bot.get_channel(party.channel_id) if use_cache else None
        if channel is None:
            channel = await bot.fetch_channel(party.channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            return None
        return await channel.fetch_message(party.public_message_id)

    async def restore_invitations(
        self, party: Party
    ) -> tuple[dict[int, discord.Message], list[int]]:
        """Возвращает найденные приглашения и ID адресатов с удалённым сообщением."""
        bot = self.cog.bot
        restored: dict[int, discord.Message] = {}
        missing: list[int] = []
        for user_id, (channel_id, message_id) in tuple(party.dm_message_ids.items()):
            try:
                user = bot.get_user(user_id) or await bot.fetch_user(user_id)
                dm = await user.create_dm()
                if dm.id != channel_id:
                    raise ValueError("Сохранённое приглашение не принадлежит участнику")
                restored[user_id] = await dm.fetch_message(message_id)
            except discord.NotFound:
                missing.append(user_id)
            except discord.HTTPException as error:
                # После временной ошибки адресат должен остаться в снимке для повтора.
                logger.warning("Не удалось восстановить DM сбора %s: %s", party.id, error)
        return restored, missing

    def _dm_view_for(self, party: Party, user_id: int) -> discord.ui.LayoutView:
        if party.finalized:
            return self.card_view(party, finalized=True)
        if party.phase is PartyPhase.READY_CHECK:
            if user_id in party.confirmed:
                return self.card_view(party)
            if party.is_candidate(user_id):
                return PartyConfirmView(cog=self.cog, party=party)
        return PartyView(cog=self.cog, party=party)

    async def _edit(
        self,
        party: Party,
        message: discord.Message,
        *,
        recipient: int | None = None,
        close: bool = False,
    ) -> bool:
        try:
            was_finalized = party.finalized
            if close:
                view = self.card_view(party, finalized=True)
            elif recipient is None:
                view = self.card_view(party)
            else:
                view = self._dm_view_for(party, recipient)
            await message.edit(view=view)
            # Медленный edit не должен вернуть кнопки или старый заголовок после закрытия.
            if not close and not was_finalized and party.finalized:
                await message.edit(view=self.card_view(party, finalized=True))
        except discord.NotFound:
            return True
        except discord.HTTPException as error:
            if recipient is None:
                logger.warning(
                    "Не удалось обновить публичную карточку пати %s: %s", party.id, error
                )
            elif close:
                logger.warning("Не удалось снять кнопки в DM юзера %s: %s", recipient, error)
            else:
                logger.warning("DM edit для юзера %s упал: %s", recipient, error)
            return False
        return True

    async def refresh_public(self, party: Party) -> bool:
        """Обновляет карточку в канале, считая удаление окончательным результатом."""
        guild = self.cog.bot.get_guild(party.guild_id)
        try:
            message = await self.fetch_public(party, use_cache=bool(guild))
        except discord.NotFound:
            return True
        except discord.HTTPException as error:
            logger.warning("fetch_message %s упал: %s", party.public_message_id, error)
            return False
        return message is not None and await self._edit(party, message)

    async def refresh_dms(self, party: Party, *, close: bool = False) -> bool:
        """Обновляет личные приглашения и сообщает, все ли правки завершились."""
        if not party.dm_messages:
            return True
        results = await asyncio.gather(
            *(
                self._edit(party, msg, recipient=uid, close=close)
                for uid, msg in party.dm_messages.items()
            ),
            return_exceptions=True,
        )
        return all(result is True for result in results)

    async def refresh_all(self, party: Party) -> None:
        """Параллельно обновляет сообщение в канале и личные приглашения."""
        await asyncio.gather(
            self.refresh_public(party), self.refresh_dms(party), return_exceptions=True
        )

    async def refresh_check(self, party: Party) -> None:
        """Обновляет личные кнопки подтверждения перед публичной карточкой."""
        await self.refresh_dms(party)
        await self.refresh_public(party)

    async def nudge_user(self, party: Party, user_id: int, text: str) -> None:
        """Просит участника подтвердить место в личном сообщении."""
        msg = party.dm_messages.get(user_id)
        if msg is None:
            return
        try:
            await msg.channel.send(f"<@{user_id}> {text}")
        except (discord.Forbidden, discord.HTTPException) as e:
            logger.info(f"Не удалось пнуть юзера {user_id} в чеке: {e}")

    async def remind_start(self, party: Party, recipients: list[int]) -> None:
        """Отправляет напоминание тем, кто всё ещё участвует в незакрытом сборе."""
        guild = self.cog.bot.get_guild(party.guild_id)
        timestamp = int(party.deadline.timestamp())
        text = f"Скоро играем: <t:{timestamp}:t> · <t:{timestamp}:R>.\n{_public_url(party)}"

        async def notify(user_id: int) -> None:
            message = party.dm_messages.get(user_id)
            target = message.channel if message else (guild.get_member(user_id) if guild else None)
            if target is None or user_id not in party.joined_order or party.finalized:
                return
            try:
                async with asyncio.timeout(10):
                    await target.send(text, allowed_mentions=discord.AllowedMentions.none())
            except (TimeoutError, discord.HTTPException):
                logger.info(
                    "Не удалось доставить напоминание сбора %s участнику %s", party.id, user_id
                )

        await asyncio.gather(*(notify(user_id) for user_id in recipients))
