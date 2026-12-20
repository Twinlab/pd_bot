"""Счётчики шуточных замеров. История отдельных вызовов не хранится."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from utils.json_state import save_snapshot
from utils.time_utils import MOSCOW_TZ

logger = logging.getLogger("bot.penis.stats")


@dataclass(frozen=True, slots=True)
class Roll:
    """Результат одной выдачи. Аномалии и отсутствие не имеют числовой длины."""

    length: int | None
    kind: str = "normal"
    nuance: str | None = None
    events: tuple[str, ...] = ()
    before_cut: int | None = None


def group_winners(rolls: dict[int, Roll]) -> set[int]:
    """Отдаёт первое место всем с равным максимумом без нюанса."""
    eligible = {uid: r.length for uid, r in rolls.items() if r.length is not None and not r.nuance}
    best = max(eligible.values(), default=None)
    return {uid for uid, n in eligible.items() if n == best}


class _Counters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    calls: int = 0
    self_calls: int = 0
    other_calls: int = 0
    received: int = 0
    days: int = 0
    last_day: str = ""
    minute: int = 0
    minute_calls: int = 0
    peak_minute: int = 0
    # Гистограмма позволяет восстановить сумму, медиану и крайние значения.
    lengths: list[int] = Field(default_factory=lambda: [0] * 31, min_length=31, max_length=31)
    events: dict[str, int] = Field(default_factory=dict)
    previous: int | None = None
    max_jump: int = 0
    streaks: dict[str, int] = Field(default_factory=dict)
    records: dict[str, int] = Field(default_factory=dict)
    group_rounds: int = 0
    group_wins: int = 0

    def call(self, now: datetime) -> None:
        self.calls += 1
        day = now.date().isoformat()
        if self.last_day != day:
            self.days += 1
            self.last_day = day
        minute = int(now.timestamp()) // 60
        if self.minute != minute:
            self.minute, self.minute_calls = minute, 0
        self.minute_calls += 1
        self.peak_minute = max(self.peak_minute, self.minute_calls)

    def event(self, key: str) -> None:
        self.events[key] = self.events.get(key, 0) + 1

    def streak(self, name: str, matches: bool) -> None:
        count = self.streaks.get(name, 0) + 1 if matches else 0
        self.streaks[name] = count
        self.records[name] = max(count, self.records.get(name, 0))

    def measure(self, roll: Roll) -> None:
        for event in roll.events:
            self.event(event)
        if roll.kind != "normal":
            self.event(roll.kind)
        if roll.nuance:
            self.event(roll.nuance)
        n = roll.length
        if n is not None:
            self.lengths[n] += 1
            if self.previous is not None:
                self.max_jump = max(self.max_jump, abs(n - self.previous))
        self.streak("small", n is not None and n < 5)
        self.streak("large", n is not None and n > 20)
        self.streak("nuance", bool(roll.nuance))
        if n != self.previous:
            self.streaks["same"] = 0
        self.streak("same", n is not None)
        self.previous = n


class _Stats(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    users: dict[int, _Counters]
    total_cm: int = 0
    group_cm: int = 0
    group_calls: int = 0
    ping_calls: int = 0

    def user(self, uid: int) -> _Counters:
        if uid not in self.users:
            self.users[uid] = _Counters()
        return self.users[uid]


class PenisStats:
    """Один атомарно заменяемый снимок на сервер, без сообщений и пар участников."""

    def __init__(self, path: Path = Path("data/penis_stats.json")) -> None:
        self.path = path
        self._lock = asyncio.Lock()
        self._data: _Stats | None = None

    def _load(self) -> _Stats:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return _Stats(users={})
        return _Stats.model_validate_json(raw)

    async def record(self, caller: int, rolls: dict[int, Roll], *, group: bool = False) -> None:
        """Считает отправленные результаты. Пустая выборка означает замер пинга."""
        async with self._lock:
            try:
                if self._data is None:
                    self._data = await asyncio.to_thread(self._load)
                data = self._data
                author = data.user(caller)
                author.call(datetime.now(MOSCOW_TZ))
                if group:
                    data.group_calls += 1
                    winners = group_winners(rolls)
                    for uid, roll in rolls.items():
                        person = data.user(uid)
                        person.group_rounds += 1
                        if "shared" in roll.events:
                            person.event("shared")
                        data.group_cm += roll.length or 0
                        if uid in winners:
                            person.group_wins += 1
                elif rolls:
                    uid, roll = next(iter(rolls.items()))
                    if caller == uid:
                        author.self_calls += 1
                    else:
                        author.other_calls += 1
                        data.user(uid).received += 1
                    data.user(uid).measure(roll)
                    data.total_cm += roll.length or 0
                else:
                    data.ping_calls += 1
                await save_snapshot(self.path, data, indent=None)
            except Exception as error:
                # Статистика не должна порождать повторную выдачу или заменять битый файл.
                logger.error("Не удалось сохранить статистику /penis (%s)", type(error).__name__)
