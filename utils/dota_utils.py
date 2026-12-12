"""Роли, медали, режимы и статистика матчей Dota 2 по данным STRATZ."""

import logging
import re
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger("bot.utils.dota_utils")

_POSITION_PATTERN = re.compile(r"^POSITION_(\d+)$")


def get_role(player_position: str | None) -> str:
    """Возвращает роль по позиции вида ``1`` или ``POSITION_1``, иначе ``Unknown``."""
    if not player_position:
        return "Unknown"

    value = str(player_position)
    match = _POSITION_PATTERN.match(value)
    if match:
        value = match.group(1)

    roles = {"1": "Carry", "2": "Mid", "3": "Offlane", "4": "Support", "5": "Support"}
    return roles.get(value, "Unknown")


def convert_average_rank_to_medal(average_rank: int | None) -> str:
    """Преобразует ранг в медаль и звёзды. Например, 52 соответствует Legend II."""
    if not average_rank or average_rank == 0:
        return "Unknown"

    medals = ["Herald", "Guardian", "Crusader", "Archon", "Legend", "Ancient", "Divine", "Immortal"]
    roman_numerals = ["", "I", "II", "III", "IV", "V"]

    try:
        rank_str = str(average_rank)
        medal_number = int(rank_str[0])
        stars_number = int(rank_str[1]) if len(rank_str) > 1 else 0

        if medal_number < 1 or medal_number > len(medals):
            return "Unknown"

        medal = medals[medal_number - 1]

        # У ранга Immortal нет звёзд.
        if medal_number == 8:
            return medal
        elif 0 <= stars_number < len(roman_numerals):
            return f"{medal} {roman_numerals[stars_number]}"
        else:
            return medal

    except (
        IndexError,
        ValueError,
        TypeError,
    ):
        logger.warning(f"Не удалось преобразовать ранг: {average_rank}")
        return "Unknown"


def get_game_mode(game_mode_id: int | None, lobby_type_id: int | None = None) -> str:
    """Определяет название режима по его ID и типу лобби."""
    if game_mode_id is None:
        return "Unknown"

    game_modes = {
        1: "All Pick",
        2: "Captains Mode",
        3: "Random Draft",
        4: "Single Draft",
        5: "All Random",
        22: "All Pick",  # Старый ID для All Pick
        23: "Turbo",
    }

    lobby_types = {
        0: "Normal",
        1: "Practice",
        2: "Tournament",
        3: "Tutorial",
        4: "Co-op Bots",
        5: "Ranked Team MM",
        6: "Ranked Solo MM",
        7: "Ranked",
        8: "1v1 Mid",
        9: "Battle Cup",
    }

    # У All Pick с ID 22 тип лобби отличает рейтинговый матч от обычного.
    if game_mode_id == 22 and lobby_type_id == 7:
        return "Ranked"
    elif game_mode_id == 22 and lobby_type_id == 0:
        return "Unranked"
    elif game_mode_id == 23:
        return "Turbo"

    game_mode_str = (
        game_modes.get(game_mode_id, f"Mode {game_mode_id}")
        if game_mode_id is not None
        else "Unknown Mode"
    )
    lobby_type_str = lobby_types.get(lobby_type_id, "") if lobby_type_id is not None else ""

    if lobby_type_str and not game_mode_str.startswith("Mode"):
        if lobby_type_id == 7 and game_mode_id == 22:
            return "Ranked"
        return f"{lobby_type_str} {game_mode_str}"

    if lobby_type_str:
        return lobby_type_str

    return game_mode_str


def get_win_rates(
    player_matches: list[dict[str, Any]], num_days: int = 7
) -> tuple[list[int], list[int], int, int]:
    """Считает победы и поражения за последние ``num_days`` суток.

    Args:
        player_matches: Матчи с полями ``startDateTime`` и ``players``.
        num_days: Число суточных интервалов.

    Returns:
        Два списка побед и поражений по суткам и два итога за весь период.
        Индекс 0 соответствует последним 24 часам.
    """
    now = datetime.now(UTC)
    daily_wins = [0] * num_days
    daily_losses = [0] * num_days
    total_period_wins = 0
    total_period_losses = 0

    for match in player_matches:
        if (
            not match
            or "startDateTime" not in match
            or "players" not in match
            or not match["players"]
        ):
            logger.warning("Пропуск матча из-за отсутствия данных в get_win_rates")
            continue

        try:
            match_time = datetime.fromtimestamp(match["startDateTime"], UTC)
        except (TypeError, ValueError):
            logger.warning(f"Некорректный timestamp в матче: {match.get('startDateTime')}")
            continue

        delta_days = (now - match_time).days

        if 0 <= delta_days < num_days:
            try:
                # В запросе список игроков отфильтрован по Steam ID.
                is_victory = match["players"][0]["isVictory"]
                if is_victory:
                    daily_wins[delta_days] += 1
                    total_period_wins += 1
                else:
                    daily_losses[delta_days] += 1
                    total_period_losses += 1
            except (KeyError, IndexError, TypeError) as e:
                logger.warning(f"Ошибка при обработке данных матча в get_win_rates: {e}")

    return daily_wins, daily_losses, total_period_wins, total_period_losses
