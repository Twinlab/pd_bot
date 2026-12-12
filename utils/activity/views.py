"""Постраничный отчёт об игровой активности в Discord."""

import logging
from collections import defaultdict

import discord
from discord import ButtonStyle, Interaction, ui
from discord.ext import commands

from .helpers import format_time_short

logger = logging.getLogger("bot.utils.activity")

DISCORD_MESSAGE_MAX_LENGTH = 2000
# При перелистывании меняется длина подписи с номером страницы.
_PAGE_SIZE_SAFETY_MARGIN = 50


class ActivityView(ui.View):
    """Переключает страницы отчёта и группировку по игрокам или играм."""

    def __init__(
        self,
        bot: discord.Client,
        data: dict[int, dict[str, int]],
        ctx: commands.Context | None = None,
        report_type: str = "daily",
        date_str: str = "",
    ):
        """Инициализирует представление статистики активности.

        Args:
            bot: Экземпляр бота Discord (для доступа к гильдиям/участникам).
            data: Словарь с данными активности {user_id: {game_name: seconds}}.
            ctx: Контекст команды (если вызвано командой, для получения гильдии).
            report_type: Тип отчета ("daily" для автоматического, "command" для ручного).
            date_str: Строка с датой для добавления к заголовку (например, " (01.05.2025)").
        """
        from config.settings import get_settings

        settings = get_settings()

        super().__init__(timeout=settings.activity.view_timeout)
        self.bot = bot
        self.data = data
        self.ctx = ctx
        self.report_type = report_type
        self.date_str = date_str
        self.current_page = 0
        self.view_mode = "users"
        self.max_items_per_page = 20
        self.message: discord.Message | None = None

        self.prepare_data()
        self._update_buttons()

    def _get_guild(self) -> discord.Guild | None:
        """Для автоматических отчётов без контекста команды берёт сервер из кэша."""
        if self.ctx and self.ctx.guild:
            return self.ctx.guild
        return self.bot.guilds[0] if self.bot.guilds else None

    def prepare_data(self) -> None:
        """Готовит страницы обоих режимов с учётом лимита Discord на длину сообщения."""
        self.users_data: dict[int, dict[str, int]] = {}
        for user_id, activities in self.data.items():
            filtered_activities = {game: time for game, time in activities.items() if time > 0}
            if filtered_activities:
                self.users_data[user_id] = filtered_activities

        guild = self._get_guild()
        if not guild:
            self.user_ids = sorted(self.users_data.keys())
        else:

            def get_username(user_id: int) -> str:
                member = guild.get_member(user_id)
                if member and hasattr(member, "name") and member.name:
                    return str(member.name.lower())
                return f"user_{user_id}"

            self.user_ids = sorted(self.users_data.keys(), key=get_username)

        self.games_data: dict[str, dict[int, int]] = defaultdict(dict)
        for user_id, activities in self.users_data.items():
            for game, time in activities.items():
                self.games_data[game][user_id] = time

        self.games_list = sorted(
            self.games_data.keys(),
            key=lambda g: (len(self.games_data[g]), sum(self.games_data[g].values())),
            reverse=True,
        )

        # Строки и сводка не зависят от страницы, их можно рассчитать один раз.
        self._user_lines: dict[int, str] = self._build_user_lines(guild)
        self._game_lines: dict[str, str] = self._build_game_lines()
        self._summary_cache: str = self._get_summary()

        self._user_pages: list[list[int]] = self._pack_pages_for_mode("users")
        self._game_pages: list[list[str]] = self._pack_pages_for_mode("games")
        self._recalculate_max_pages()

    def _build_user_lines(self, guild: discord.Guild | None) -> dict[int, str]:
        """Готовит строку отчёта для каждого пользователя (без заголовка раздела)."""
        lines: dict[int, str] = {}
        for user_id in self.user_ids:
            member = guild.get_member(user_id) if guild else None
            username = member.name if member else f"Пользователь {user_id}"
            activities = sorted(
                self.users_data[user_id].items(), key=lambda item: item[1], reverse=True
            )
            games_list = [
                f"{game_name} ({format_time_short(time_spent)})"
                for game_name, time_spent in activities
            ]
            lines[user_id] = f"**{username}**: " + ", ".join(games_list) + "\n"
        return lines

    def _build_game_lines(self) -> dict[str, str]:
        """Готовит строку отчёта для каждой игры (без заголовка раздела)."""
        lines: dict[str, str] = {}
        for game_name in self.games_list:
            players_data = self.games_data[game_name]
            total_time = sum(players_data.values())
            if total_time <= 0:
                continue
            players_count = len(players_data)
            players_info = (
                f"{players_count} {'игрока' if 2 <= players_count <= 4 else 'игроков'}"
                if players_count > 1
                else "1 игрок"
            )
            lines[game_name] = (
                f"**{game_name}**: {players_info} ⏱️ {format_time_short(total_time)}\n"
            )
        return lines

    def _calc_page_budget(self, section_header: str) -> int:
        """Вычисляет доступную длину списка без заголовков, сводки и номера страницы."""
        report_title = "Ежедневный отчет" if self.report_type == "daily" else "Статистика"
        header = f"# 📊 {report_title} игровой активности{self.date_str}\n\n"
        # В расчёт входят два переноса строки из get_current_content и трёхзначные номера страниц.
        footer_reserve = len("\n*Страница 999/999*")
        fixed_overhead = (
            len(header) + len(section_header) + 1 + len(self._summary_cache) + footer_reserve
        )
        budget = DISCORD_MESSAGE_MAX_LENGTH - fixed_overhead - _PAGE_SIZE_SAFETY_MARGIN
        return max(budget, 200)

    def _pack_pages_for_mode(self, mode: str) -> list[list]:
        """Разбивает список ID игроков или названий игр на страницы по числу и длине строк."""
        if mode == "users":
            section_header = "## 👤 По пользователям\n"
            items: list = list(self.user_ids)
            line_map: dict = self._user_lines
        else:
            section_header = "## 🎮 По играм\n"
            items = list(self._game_lines.keys())
            line_map = self._game_lines

        budget = self._calc_page_budget(section_header)

        pages: list[list] = []
        current_page: list = []
        current_size = 0

        for item in items:
            line_len = len(line_map.get(item, ""))
            would_overflow_size = current_page and (current_size + line_len > budget)
            would_overflow_count = len(current_page) >= self.max_items_per_page
            if would_overflow_size or would_overflow_count:
                pages.append(current_page)
                current_page = []
                current_size = 0
            current_page.append(item)
            current_size += line_len
            if line_len > budget:
                # Одиночную запись нельзя разделить между страницами.
                logger.warning(
                    "ActivityView: одиночная запись (%s) длиной %d превышает бюджет страницы %d",
                    item,
                    line_len,
                    budget,
                )

        if current_page:
            pages.append(current_page)
        if not pages:
            # Пустому отчёту нужна страница для отображения заголовка и сводки.
            pages.append([])
        return pages

    def _recalculate_max_pages(self) -> None:
        """Пересчитывает максимальное количество страниц в зависимости от режима."""
        pages = self._user_pages if self.view_mode == "users" else self._game_pages
        self.max_pages = max(1, len(pages))
        if self.current_page >= self.max_pages:
            self.current_page = 0

    def _update_buttons(self) -> None:
        """Обновляет состояние кнопок (включены/выключены, текст)."""
        for item in self.children:
            if not isinstance(item, ui.Button):
                continue
            if item.custom_id == "toggle_mode_button":
                item.label = "По играм" if self.view_mode == "users" else "По пользователям"
            elif item.custom_id == "prev_button":
                item.disabled = self.current_page == 0
            elif item.custom_id == "next_button":
                item.disabled = self.current_page >= self.max_pages - 1

    def get_current_content(self) -> str:
        """Формирует текст текущей страницы для отправки в Discord."""
        report_title = "Ежедневный отчет" if self.report_type == "daily" else "Статистика"
        header = f"# 📊 {report_title} игровой активности{self.date_str}\n\n"

        if self.view_mode == "users":
            content = self._get_users_content()
        else:
            content = self._get_games_content()

        # При расчёте длины страницы учитывалась именно эта сводка.
        summary = getattr(self, "_summary_cache", None) or self._get_summary()
        footer = f"\n*Страница {self.current_page + 1}/{self.max_pages}*"
        return header + content + "\n" + summary + footer

    def _get_users_content(self) -> str:
        """Формирует содержимое для режима отображения "по пользователям"."""
        content = "## 👤 По пользователям\n"
        if not self._user_pages or self.current_page >= len(self._user_pages):
            return content + "*Нет данных для отображения на этой странице.*\n"

        current_user_ids = self._user_pages[self.current_page]
        if not current_user_ids:
            return content + "*Нет данных для отображения на этой странице.*\n"

        for user_id in current_user_ids:
            content += self._user_lines[user_id]
        return content

    def _get_games_content(self) -> str:
        """Формирует содержимое для режима отображения "по играм"."""
        content = "## 🎮 По играм\n"
        if not self._game_pages or self.current_page >= len(self._game_pages):
            return content + "*Нет данных для отображения на этой странице.*\n"

        current_games = self._game_pages[self.current_page]
        if not current_games:
            return content + "*Нет данных для отображения на этой странице.*\n"

        for game_name in current_games:
            content += self._game_lines[game_name]
        return content

    def _get_summary(self) -> str:
        """Собирает общую статистику и определяет самую популярную игру."""
        total_users = len(self.users_data)
        total_games = len(self.games_data)

        most_popular_game: str | None = None
        max_players = 0
        for game, players in self.games_data.items():
            if len(players) > max_players:
                max_players = len(players)
                most_popular_game = game

        total_time = sum(
            sum(user_activities.values()) for user_activities in self.users_data.values()
        )

        summary = "## 📊 Общая статистика\n"
        summary += f"Всего игроков: {total_users} | "
        summary += f"Уникальных игр: {total_games} | "
        summary += f"Общее время: {format_time_short(total_time)}"
        if most_popular_game:
            players_str = (
                f"{max_players} {'игрока' if 2 <= max_players <= 4 else 'игроков'}"
                if max_players > 1
                else "1 игрок"
            )
            summary += f"\nСамая популярная игра: **{most_popular_game}** ({players_str})"
        return summary

    @ui.button(label="⬅️ Назад", style=ButtonStyle.gray, custom_id="prev_button")
    async def previous_button(self, interaction: Interaction, button: ui.Button) -> None:
        """Переключает на предыдущую страницу."""
        if self.current_page > 0:
            self.current_page -= 1
            self._update_buttons()
            await interaction.response.edit_message(content=self.get_current_content(), view=self)
        else:
            await interaction.response.defer()

    @ui.button(label="По играм", style=ButtonStyle.blurple, custom_id="toggle_mode_button")
    async def toggle_mode(self, interaction: Interaction, button: ui.Button) -> None:
        """Переключает режим отображения (пользователи/игры)."""
        self.view_mode = "games" if self.view_mode == "users" else "users"
        self.current_page = 0
        self._recalculate_max_pages()
        self._update_buttons()
        await interaction.response.edit_message(content=self.get_current_content(), view=self)

    @ui.button(label="Вперед ➡️", style=ButtonStyle.gray, custom_id="next_button")
    async def next_button(self, interaction: Interaction, button: ui.Button) -> None:
        """Переключает на следующую страницу."""
        if self.current_page < self.max_pages - 1:
            self.current_page += 1
            self._update_buttons()
            await interaction.response.edit_message(content=self.get_current_content(), view=self)
        else:
            await interaction.response.defer()

    async def on_timeout(self) -> None:
        """Отключает кнопки при истечении времени ожидания."""
        for item in self.children:
            if isinstance(item, (ui.Button, ui.Select)):
                item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                # Исходное сообщение могли удалить до истечения таймаута.
                pass
