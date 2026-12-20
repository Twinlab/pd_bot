"""Временные эффекты измерителя. Время истечения отсчитывается по монотонным часам."""

import random
from collections import deque
from dataclasses import dataclass, field, replace

from config.settings import PenisConfig
from utils.penis_stats import Roll

CURSES = ("fixed", "micro", "giant", "cheek", "back", "mirror", "mutant", "binary", "quantum")


@dataclass(slots=True)
class Player:
    """Серия собственных замеров и максимум один личный эффект."""

    last: float | None = None
    attempts: int = 0
    recent: deque[float] = field(default_factory=lambda: deque(maxlen=8))
    previous: int | None = None
    large: int = 0
    effect: str = ""
    until: float = 0
    value: int = 0
    immunity: float = 0

    def apply(self, roll: Roll, now: float, rng: random.Random) -> Roll:
        """Другие игроки видят эффект, но не запускают и не продлевают его."""
        if roll.kind == "forced" or self.until <= now:
            return roll
        if self.effect == "dry":
            return Roll(None, "dry")
        if self.effect == "shrink":
            return Roll(self.value)
        if roll.length is None:
            return roll
        match self.effect:
            case "fixed":
                return Roll(self.value, nuance=roll.nuance)
            case "micro":
                return Roll(rng.randint(0, 3), nuance=roll.nuance)
            case "giant":
                return Roll(rng.randint(25, 30), nuance=roll.nuance)
            case "binary":
                return Roll(rng.choice((0, 1)), nuance=roll.nuance)
            case "quantum":
                return Roll(rng.choice((0, 30)), nuance=roll.nuance)
            case "back" | "cheek":
                return replace(roll, nuance=self.effect)
            case "mirror":
                return replace(roll, kind="reverse")
            case "mutant":
                return replace(roll, kind=rng.choice(("reverse", "double", "wavy")))
            case "cut":
                return Roll(min(self.value, roll.length), nuance=roll.nuance)
        return roll

    def _dry(self, now: float, rng: random.Random, reason: str) -> Roll:
        seconds = rng.choice((300, 300, 600, 600, 1200))
        self.effect = "dry"
        self.until = now + seconds
        self.immunity = now + 7200
        self.previous = None
        self.large = 0
        self.recent.clear()
        self.attempts = 0
        return Roll(None, "dried", events=(reason, f"dry_{seconds}"))

    def own(self, roll: Roll, now: float, cfg: PenisConfig, rng: random.Random) -> Roll:
        """Меняет личное состояние только при замере себя."""
        if roll.kind == "forced":
            return roll
        if self.effect == "dry":
            if now < self.until:
                return Roll(None, "dry")
            self.effect = ""
            self.last = None
            self.previous = 1
            return Roll(1, "regrown")
        if self.last is None or now - self.last >= 60:
            self.attempts = 0
        self.last = now
        self.attempts += 1
        self.recent.append(now)
        while now - self.recent[0] >= 60:
            self.recent.popleft()
        if self.effect == "shrink" and now < self.until:
            if self.value == 0:
                return self._dry(now, rng, "shrink_end")
            self.value = max(0, self.value - rng.randint(2, 6))
            self.until = now + 120
            return Roll(self.value)
        if self.until <= now:
            self.effect = ""
        if self.effect:
            return self.apply(roll, now, rng)
        n = roll.length
        if n is None:
            self.previous = None
            self.large = 0
            return roll
        if now >= self.immunity:
            if rng.random() < cfg.vanish_chance:
                return self._dry(now, rng, "vanish")
            if self.previous == 0 and n == 0:
                return self._dry(now, rng, "double_zero")
            if self.large >= 3 and rng.random() < 0.05:
                return self._dry(now, rng, "overload")
            if len(self.recent) >= 4:
                chance = min(0.08, cfg.dry_chance + 0.01 * (len(self.recent) - 4))
                if cfg.dry_chance and rng.random() < chance:
                    if n >= 8 and rng.random() < 0.35:
                        self.effect = "shrink"
                        self.until = now + 120
                        self.value = n
                        self.immunity = now + 7200
                        return Roll(n, "shrinking")
                    return self._dry(now, rng, "spam")
            if n > 8 and rng.random() < cfg.cut_chance:
                self.effect = "cut"
                self.value = 8
                self.until = now + 900
                self.immunity = now + 7200
                return Roll(8, "cut", before_cut=n)
            if rng.random() < cfg.curse_chance:
                self.effect = rng.choice(CURSES)
                self.until = now + rng.randint(5, 15) * 60
                self.value = n
                self.immunity = now + 7200
                self.large = 0
                self.previous = None
                return replace(self.apply(roll, now, rng), events=("curse_" + self.effect,))
        self.previous = n
        self.large = self.large + 1 if n > 20 else 0
        return roll


@dataclass(frozen=True, slots=True)
class Source:
    """Только ID исходного сообщения, участник и вид нюанса."""

    message: int
    uid: int
    kind: str
    expires: float


@dataclass(slots=True)
class Chain:
    """Участник, завершающий цепочку, определяется случайным номером по порядку."""

    kind: str
    remaining: int
    seen: set[int]
    expires: float


@dataclass(slots=True)
class Room:
    """В канале хранится до одного совпадения на каждый возможный размер."""

    links: dict[int, Source] = field(default_factory=dict)
    chain: Chain | None = None

    def expire(self, now: float) -> None:
        """Убирает просроченные ссылки и заражение."""
        self.links = {n: s for n, s in self.links.items() if s.expires > now}
        if self.chain and now >= self.chain.expires:
            self.chain = None

    def infect(self, uid: int, roll: Roll) -> Roll:
        """Каждый новый участник может продолжить цепь только один раз."""
        chain = self.chain
        if not chain or uid in chain.seen or roll.length is None:
            return roll
        chain.seen.add(uid)
        if chain.remaining:
            chain.remaining -= 1
            return replace(roll, nuance=chain.kind, events=("infected",))
        self.chain = None
        return replace(roll, nuance=None, events=("finish_" + chain.kind,))

    def remember(
        self,
        uid: int,
        roll: Roll,
        message: int,
        now: float,
        cfg: PenisConfig,
        rng: random.Random,
        *,
        natural: bool = True,
    ) -> None:
        """Запоминает нюанс только после его появления в чате."""
        if not roll.nuance or roll.length is None:
            return
        self.links[roll.length] = Source(message, uid, roll.nuance, now + 1800)
        if natural and not self.chain and not roll.events and rng.random() < cfg.infection_chance:
            self.chain = Chain(roll.nuance, rng.randint(2, 4), {uid}, now + 300)
