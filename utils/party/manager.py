"""Состояние активных сборов и порядок перехода из резерва в основной состав.

Сборы на выбранное время остаются открытыми до начала игры. Для старых
сохранённых сборов с досрочным завершением поддерживается проверка готовности.
"""

from __future__ import annotations

import asyncio
import enum
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import discord


class PartyPhase(enum.Enum):
    """Фаза жизненного цикла сбора."""

    COLLECTING = "collecting"
    READY_CHECK = "ready_check"


@dataclass
class ReadyCheckTick:
    """Изменения состава за один шаг проверки готовности.

    Attributes:
        changed: Нужно ли обновить карточку.
        promoted: Участники, которым пора отправить запрос подтверждения.
        dropped: Участники, не подтвердившие участие в срок.
        finished: ``success`` для полного состава, ``partial`` при исчерпанном резерве
            или ``None``, пока проверка продолжается.
    """

    changed: bool = False
    promoted: list[int] = field(default_factory=list)
    dropped: list[int] = field(default_factory=list)
    finished: str | None = None


@dataclass
class Party:
    """Состояние сбора с момента публикации до закрытия.

    Первые ``count`` участников из ``joined_order`` составляют основу, остальные
    попадают в резерв. Инициатор занимает первое место при создании сбора.

    ``dm_messages`` хранит объекты Discord для обновления приглашений, а
    ``dm_message_ids`` — пары ID канала и сообщения для восстановления после перезапуска.
    Флаги попыток уведомления и напоминания защищают от повторных отправок.
    """

    id: str
    guild_id: int
    channel_id: int
    public_message_id: int
    role_id: int
    initiator_id: int
    count: int
    comment: str
    created_at: datetime
    deadline: datetime
    image_url: str | None = None
    finish_when_full: bool = False
    joined_order: list[int] = field(default_factory=list)
    declined_order: list[int] = field(default_factory=list)
    dm_messages: dict[int, discord.Message] = field(default_factory=dict)
    dm_message_ids: dict[int, tuple[int, int]] = field(default_factory=dict)
    last_press: dict[int, datetime] = field(default_factory=dict)
    phase: PartyPhase = PartyPhase.COLLECTING
    confirmed: list[int] = field(default_factory=list)
    confirm_deadlines: dict[int, datetime] = field(default_factory=dict)
    not_confirmed: list[int] = field(default_factory=list)
    ready_check_started: bool = False
    finalized: bool = False
    final_notice_attempted: bool = False
    reminder_attempted: bool = False

    @property
    def ready(self) -> list[int]:
        """Основной состав в порядке записи."""
        return self.joined_order[: self.count]

    @property
    def bench(self) -> list[int]:
        """Резерв в порядке записи."""
        return self.joined_order[self.count :]

    @property
    def declined(self) -> list[int]:
        """Участники, отказавшиеся от приглашения."""
        return list(self.declined_order)

    @property
    def pending_confirm(self) -> list[int]:
        """Участники основного состава, от которых ещё ждём подтверждения."""
        return [uid for uid in self.ready if uid in self.confirm_deadlines]

    def is_candidate(self, user_id: int) -> bool:
        """Проверяет, ожидается ли подтверждение от участника основного состава."""
        return user_id in self.ready and user_id in self.confirm_deadlines


class PartyManager:
    """Хранит активные сборы по ID.

    Общая блокировка защищает порядок записи и подтверждения при одновременных нажатиях.
    """

    def __init__(self) -> None:
        self._active: dict[str, Party] = {}
        self._lock: asyncio.Lock | None = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def create(
        self,
        *,
        guild_id: int,
        channel_id: int,
        public_message_id: int,
        role_id: int,
        initiator_id: int,
        count: int,
        comment: str,
        created_at: datetime,
        deadline: datetime,
        image_url: str | None = None,
        finish_when_full: bool = False,
    ) -> Party:
        """Создаёт сбор и записывает инициатора первым."""
        party = Party(
            id=uuid.uuid4().hex,
            guild_id=guild_id,
            channel_id=channel_id,
            public_message_id=public_message_id,
            role_id=role_id,
            initiator_id=initiator_id,
            count=count,
            comment=comment,
            created_at=created_at,
            deadline=deadline,
            image_url=image_url,
            finish_when_full=finish_when_full,
            joined_order=[initiator_id],
        )
        self._active[party.id] = party
        return party

    async def mark_ready(self, party_id: str, user_id: int) -> Party | None:
        """Записывает участника в конец очереди и снимает прежний отказ.

        Возвращает изменённый сбор или ``None``, если обновлять карточку не нужно.
        """
        async with self._get_lock():
            party = self._active.get(party_id)
            if party is None or party.finalized:
                return None

            was_declined = user_id in party.declined_order
            already_ready = user_id in party.joined_order

            if already_ready and not was_declined:
                return None

            if was_declined:
                party.declined_order.remove(user_id)
            if not already_ready:
                party.joined_order.append(user_id)
            return party

    async def mark_declined(self, party_id: str, user_id: int) -> Party | None:
        """Снимает участника с записи и отменяет его подтверждение.

        Инициатор не может отказаться от участия в собственном сборе.
        """
        async with self._get_lock():
            party = self._active.get(party_id)
            if party is None or party.finalized:
                return None
            if user_id == party.initiator_id:
                return None

            was_ready = user_id in party.joined_order
            already_declined = user_id in party.declined_order

            if already_declined and not was_ready:
                return None

            if was_ready:
                party.joined_order.remove(user_id)
            party.confirm_deadlines.pop(user_id, None)
            if user_id in party.confirmed:
                party.confirmed.remove(user_id)
            if not already_declined:
                party.declined_order.append(user_id)
            return party

    async def start_ready_check(
        self, party_id: str, *, now: datetime, window: timedelta
    ) -> Party | None:
        """Начинает проверку готовности заполненного состава при досрочном завершении.

        Инициатор подтверждён сразу. Остальным даётся время до ``now + window``.
        Возвращает ``None``, если проверку нельзя начать.
        """
        async with self._get_lock():
            party = self._active.get(party_id)
            if party is None or party.finalized:
                return None
            if not party.finish_when_full:
                return None
            if party.phase is PartyPhase.READY_CHECK:
                return None
            if len(party.ready) < party.count:
                return None

            party.phase = PartyPhase.READY_CHECK
            party.ready_check_started = True
            party.confirmed = [party.initiator_id]
            party.confirm_deadlines = {}
            for uid in party.ready:
                if uid != party.initiator_id:
                    party.confirm_deadlines[uid] = now + window
            return party

    async def confirm(self, party_id: str, user_id: int) -> Party | None:
        """Фиксирует подтверждение участника основы и возвращает сбор только при изменении."""
        async with self._get_lock():
            party = self._active.get(party_id)
            if party is None or party.finalized:
                return None
            if party.phase is not PartyPhase.READY_CHECK:
                return None
            if user_id not in party.ready or user_id in party.confirmed:
                return None

            party.confirm_deadlines.pop(user_id, None)
            party.confirmed.append(user_id)
            return party

    async def tick_ready_check(
        self, party_id: str, *, now: datetime, window: timedelta
    ) -> ReadyCheckTick:
        """Освобождает места по истечении срока и приглашает участников из резерва.

        Каждый новый участник основы получает полное окно подтверждения.
        Проверка заканчивается при заполнении состава или исчерпании кандидатов.
        """
        async with self._get_lock():
            party = self._active.get(party_id)
            if party is None or party.finalized or party.phase is not PartyPhase.READY_CHECK:
                return ReadyCheckTick(finished=None)

            if len(party.confirmed) >= party.count:
                return ReadyCheckTick(finished="success")

            dropped = [uid for uid, dl in party.confirm_deadlines.items() if dl <= now]
            for uid in dropped:
                del party.confirm_deadlines[uid]
                if uid in party.joined_order:
                    party.joined_order.remove(uid)
                party.not_confirmed.append(uid)

            promoted: list[int] = []
            for uid in party.ready:
                if uid in party.confirmed or uid in party.confirm_deadlines:
                    continue
                party.confirm_deadlines[uid] = now + window
                promoted.append(uid)

            if len(party.confirmed) >= party.count:
                return ReadyCheckTick(changed=True, dropped=dropped, finished="success")

            if not party.confirm_deadlines and len(party.confirmed) < party.count:
                return ReadyCheckTick(changed=True, dropped=dropped, finished="partial")

            return ReadyCheckTick(
                changed=bool(dropped or promoted), promoted=promoted, dropped=dropped
            )

    async def cancel(self, party_id: str) -> Party | None:
        """Закрывает сбор и удаляет его из списка активных под одной блокировкой."""
        async with self._get_lock():
            party = self._active.pop(party_id, None)
            if party is None:
                return None
            party.finalized = True
            return party

    def get(self, party_id: str) -> Party | None:
        """Возвращает активный сбор по ID."""
        return self._active.get(party_id)

    def list_for_initiator(self, initiator_id: int) -> list[Party]:
        """Все активные пати указанного инициатора (для /party_cancel)."""
        return [p for p in self._active.values() if p.initiator_id == initiator_id]

    def all_active(self) -> list[Party]:
        """Возвращает список активных сборов."""
        return list(self._active.values())

    def restore(self, parties: list[Party]) -> None:
        """Загружает проверенный снимок до разрешения пользовательских действий."""
        if self._active:
            raise RuntimeError("Нельзя восстановить снимок поверх активных сборов")
        self._active = {party.id: party for party in parties if not party.finalized}
