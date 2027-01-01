"""Тексты и HTML-карточки Phase 02: сезоны, клубы, стадионы, эмодзи, аудит."""

from __future__ import annotations

import html
from datetime import time
from typing import Any

from database.catalog import country_code_for_name, flag_for_country_code
from database.league_repositories import (
    AuditRecord,
    ClubRecord,
    EmojiRecord,
    ParticipantRecord,
    ReplacementRecord,
    SeasonRecord,
    StadiumRecord,
)
from services.league_models import (
    SEASON_STATUS_LABELS,
    SeasonDraftError,
    format_date,
    format_time,
    format_weekdays,
    parse_draft,
)


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def page_info(page: int, per_page: int, total: int) -> str:
    pages = max(1, (total + per_page - 1) // per_page)
    return f"Страница {page} из {pages} · всего: {total}"


def status_label(status: str) -> str:
    return SEASON_STATUS_LABELS.get(status, status)


def season_title(season: SeasonRecord) -> str:
    return f"№{season.number} «{season.name}»"


def _draft_value(draft: dict[str, Any], key: str, default: Any = "—") -> Any:
    value = draft.get(key, default)
    return default if value is None else value


def parse_ru_datetime_time(raw: str, field: str) -> time:
    from services.league_models import SeasonDraftError, parse_time_str

    try:
        return parse_time_str(raw.replace(".", ":").strip(), field)
    except SeasonDraftError:
        raise SeasonDraftError(
            f"{field}: укажите время в формате ЧЧ:ММ, например 19:00."
        ) from None


def format_draft_summary(draft: dict[str, Any]) -> str:
    lines = [
        "🧙 <b>Мастер сезона — сводка настроек</b>",
        "",
    ]
    errors: list[str] = []
    try:
        name, number, start_date, settings = parse_draft(draft)
    except SeasonDraftError as exc:
        errors.append(str(exc))
        name = str(draft.get("name", "—"))
        number = draft.get("number", "—")
        start_date = None
        settings = None
    lines.append(f"📛 Название: <b>{esc(name)}</b>")
    lines.append(f"🔢 Номер сезона: <b>{esc(number)}</b>")
    if start_date is not None:
        lines.append(f"📅 Дата начала: <b>{esc(format_date(start_date))}</b>")
    else:
        raw_start = str(draft.get("start_date", ""))
        lines.append(f"📅 Дата начала: <b>{esc(raw_start or '—')}</b>")
    if settings is not None:
        lines.extend(
            [
                "",
                f"🛡 Клубов: <b>{settings.clubs_count}</b> · "
                f"кругов регулярного этапа: <b>{settings.regular_rounds}</b> "
                f"(туров: <b>{settings.total_regular_rounds}</b>, "
                f"матчей регулярки: <b>{settings.total_regular_matches}</b>)",
                f"🗓 Игровые дни: <b>{esc(format_weekdays(settings.game_weekdays))}</b>",
                f"🕖 Начало игрового дня: <b>{esc(format_time(settings.game_day_start))}</b> · "
                f"интервал <b>{settings.match_interval_minutes}</b> мин · "
                f"макс. матчей в день: <b>{settings.max_matches_per_day}</b>",
                f"⏳ Дедлайн отписи: за <b>{settings.lineup_deadline_minutes}</b> мин до матча",
                f"🏅 Очки: победа <b>{settings.points_win}</b>, ничья "
                f"<b>{settings.points_draw}</b>, поражение <b>{settings.points_loss}</b>",
                "",
                f"🏆 Плей-офф: <b>{settings.playoff_teams}</b> команд, "
                f"матчей всего: <b>{settings.total_playoff_matches}</b>",
            ]
        )
        for stage in settings.playoff_stages:
            byes = f", прямых путёвок: {stage.byes}" if stage.byes else ""
            lines.append(
                f"• {esc(stage.title)} (<code>{esc(stage.code)}</code>): "
                f"матчей <b>{stage.matches}</b>{byes}"
            )
        lines.extend(
            [
                "",
                f"🏆 Награды тура (сборная тура, лучший игрок): "
                f"<b>{esc(format_time(settings.round_awards_time))}</b>",
                f"📊 Таблица: <b>{esc(format_time(settings.standings_time))}</b>",
                "📅 Выходные: "
                + (
                    esc(", ".join(format_date(item) for item in settings.off_dates))
                    if settings.off_dates
                    else "нет"
                ),
                "📅 Резервные даты: "
                + (
                    esc(", ".join(format_date(item) for item in settings.reserve_dates))
                    if settings.reserve_dates
                    else "нет"
                ),
                f"🌍 Часовой пояс: <b>{esc(settings.timezone)}</b>",
            ]
        )
    if errors:
        lines.extend(["", "⚠️ <b>Проверьте настройки:</b>"])
        lines.extend(f"• {esc(item)}" for item in errors)
    return "\n".join(lines)


def calendar_prompt(target: str, *, year: int, month: int) -> str:
    titles = {
        "start_date": "даты начала сезона",
        "off": "выходного дня",
        "reserve": "резервной даты",
    }
    title = titles.get(target, "даты")
    return (
        f"📅 <b>Календарь: выбор {esc(title)}</b>\n\n"
        f"Открыт месяц: <b>{month:02d}.{year}</b>\n"
        "Выберите день, переключите месяц/год стрелками или отправьте дату "
        "текстом в формате <code>ДД.ММ.ГГГГ</code>."
    )


def format_seasons_menu(
    seasons: list[SeasonRecord],
    total: int,
    page: int,
    per_page: int,
    timezone: str,
) -> str:
    lines = [
        "🏆 <b>Сезоны</b>",
        "<i>Черновики, активные сезоны, завершённые и архив. "
        "Настройки хранятся отдельно для каждого сезона.</i>",
        "",
    ]
    if not seasons:
        lines.append("Сезонов пока нет. Нажмите «➕ Создать сезон».")
    else:
        lines.append(page_info(page, per_page, total))
        for season in seasons:
            icon = {
                "draft": "📝",
                "active": "🟢",
                "finished": "🏁",
                "archived": "🗄",
            }.get(season.status, "•")
            lines.append(
                f"• {icon} <b>№{season.number} «{esc(season.name)}»</b> · "
                f"{esc(status_label(season.status))} · старт "
                f"{esc(format_date(season.start_date))} · "
                f"участников: {season.active_participants_count}/{season.settings.clubs_count}"
            )
    return "\n".join(lines)


def format_season_card(season: SeasonRecord) -> str:
    settings = season.settings
    lines = [
        f"🏆 <b>Сезон {esc(season_title(season))}</b>",
        f"Статус: <b>{esc(status_label(season.status))}</b> · "
        f"старт: <b>{esc(format_date(season.start_date))}</b>",
        "Публичная статистика · " + ("видимость включена" if season.is_public else "сезон скрыт"),
        f"Создан: {esc(season.created_at.strftime('%d.%m.%Y %H:%M'))} UTC · "
        f"участников: <b>{season.active_participants_count}</b> "
        f"из <b>{settings.clubs_count}</b>",
        "",
        "⚙️ <b>Настройки сезона</b>",
        f"• Клубов: <b>{settings.clubs_count}</b> · кругов: "
        f"<b>{settings.regular_rounds}</b> · туров: <b>{settings.total_regular_rounds}</b>",
        f"• Игровые дни: <b>{esc(format_weekdays(settings.game_weekdays))}</b>, начало в "
        f"<b>{esc(format_time(settings.game_day_start))}</b>, интервал "
        f"<b>{settings.match_interval_minutes}</b> мин, макс. матчей в день "
        f"<b>{settings.max_matches_per_day}</b>",
        f"• Дедлайн отписи: за <b>{settings.lineup_deadline_minutes}</b> мин",
        f"• Очки: <b>{settings.points_win}/{settings.points_draw}/{settings.points_loss}</b>",
        f"• Плей-офф: <b>{settings.playoff_teams}</b> команд · "
        + ", ".join(
            f"{esc(stage.title)} — {stage.matches} матч."
            + (f" (+{stage.byes} путёвок)" if stage.byes else "")
            for stage in settings.playoff_stages
        ),
        f"• Награды тура: <b>{esc(format_time(settings.round_awards_time))}</b> · "
        f"таблица: <b>{esc(format_time(settings.standings_time))}</b>",
        "• Выходные: "
        + (
            esc(", ".join(format_date(item) for item in settings.off_dates))
            if settings.off_dates
            else "нет"
        ),
        "• Резервные даты: "
        + (
            esc(", ".join(format_date(item) for item in settings.reserve_dates))
            if settings.reserve_dates
            else "нет"
        ),
        f"• Часовой пояс: <b>{esc(settings.timezone)}</b>",
    ]
    if season.copied_from_season_id is not None:
        lines.append(
            f"• Настройки скопированы из сезона #{season.copied_from_season_id}"
        )
    return "\n".join(lines)


def format_participants(participants: list[ParticipantRecord], season: SeasonRecord) -> str:
    lines = [
        f"👥 <b>Участники сезона {esc(season_title(season))}</b>",
        "",
    ]
    if not participants:
        lines.append("Участников пока нет.")
    for participant in participants:
        status = {
            "active": "🟢 активен",
            "replaced": "🔄 заменён",
            "withdrawn": "🚫 снят",
        }.get(participant.status, participant.status)
        lines.append(
            f"• Слот #{participant.id} · {esc(participant.badge)} "
            f"<b>{esc(participant.club_full_name)}</b> "
            f"· {status}"
        )
    return "\n".join(lines)


def format_participant_picker(
    season: SeasonRecord,
    clubs: list[ClubRecord],
    *,
    total: int,
    page: int,
    per_page: int,
    selected_count: int,
    free_slots: int,
    query: str = "",
    country_label: str = "",
) -> str:
    lines = [
        f"➕ <b>Добавить клубы в сезон {esc(season_title(season))}</b>",
        "",
        f"Лимит сезона: <b>{season.settings.clubs_count}</b> клубов · "
        f"активных участников: <b>{season.active_participants_count}</b> · "
        f"свободных слотов: <b>{free_slots}</b>",
        f"Выбрано: <b>{selected_count}</b> из <b>{free_slots}</b> доступных слотов",
    ]
    if query or country_label:
        parts = []
        if query:
            parts.append(f"поиск «{esc(query)}»")
        if country_label:
            parts.append(f"страна: {esc(country_label)}")
        lines.append("🔎 Фильтры: <b>" + " · ".join(parts) + "</b>")
    lines.append("")
    if not clubs:
        if query or country_label:
            lines.append(
                "Клубы по заданным фильтрам не найдены. Измените или сбросьте фильтры."
            )
        else:
            lines.append(
                "Нет доступных клубов для добавления: все клубы уже участвуют в сезоне "
                "или находятся в архиве."
            )
    else:
        lines.append(page_info(page, per_page, total))
        lines.append(
            "<i>Отмечайте клубы кнопками (✅ — выбран). Можно выбрать несколько клубов "
            "и подтвердить состав одной кнопкой. Клубы, уже участвующие в сезоне, скрыты.</i>"
        )
    return "\n".join(lines)


def format_clubs_list(
    clubs: list[ClubRecord],
    total: int,
    page: int,
    per_page: int,
    *,
    query: str = "",
    country_label: str = "",
    without_emoji: bool = False,
    without_count: int = 0,
    filters_active: bool = False,
) -> str:
    lines = [
        "🛡 <b>Клубы</b>",
        "<i>Каталог лиги в алфавитном порядке. Нажмите на клуб, чтобы открыть карточку. "
        "💎 — назначена Premium-эмблема, иначе используется резервный флаг страны.</i>",
        "",
    ]
    if filters_active:
        parts = []
        if query:
            parts.append(f"поиск «{esc(query)}»")
        if country_label:
            parts.append(f"страна: {esc(country_label)}")
        if without_emoji:
            parts.append(f"без Premium-эмблемы ({without_count})")
        lines.append("🔎 Фильтры: <b>" + " · ".join(parts) + "</b>")
        lines.append("")
    if not clubs:
        if filters_active:
            lines.append("Клубы по заданным фильтрам не найдены. Измените или сбросьте фильтры.")
        else:
            lines.append("Клубов пока нет. Нажмите «➕ Добавить клуб».")
    else:
        lines.append(page_info(page, per_page, total))
        for club in clubs:
            premium = "💎" if club.premium_emoji_id else ""
            lines.append(
                f"• #{club.id} {esc(club.badge)} <b>{esc(club.full_name)}</b> "
                f"{premium}"
                + (f" · {esc(club.country)}" if club.country else "")
            )
    return "\n".join(lines)


def format_club_card(club: ClubRecord) -> str:
    badge = club.badge
    if club.premium_emoji_id:
        emblem_text = (
            ("<b>" + esc(club.emoji_name) + "</b> " if club.emoji_name else "")
            + f"<code>{esc(club.premium_emoji_id)}</code>"
        )
        emblem_line = f"💎 Premium-эмблема: {emblem_text}"
        if club.emoji_library_id is None:
            emblem_line += " · не в библиотеке"
    else:
        flag = flag_for_country_code(club.country_code) or flag_for_country_code(
            country_code_for_name(club.country)
        )
        flag_hint = " (флаг страны)" if flag and badge == flag else ""
        emblem_line = (
            "💎 Premium-эмблема: не назначена · резервное оформление: "
            f"{esc(badge)}{flag_hint}"
        )
    country_line = f"🌍 Страна: <b>{esc(club.country or 'не указана')}</b>"
    if club.country_code:
        country_line += f" · код <code>{esc(club.country_code)}</code>"
    lines = [
        f"🛡 <b>Клуб #{club.id}</b>",
        "",
        f"Оформление: {esc(badge)}"
        + (" · Premium-эмблема" if club.premium_emoji_id else " · резервное оформление"),
        f"📛 Полное название: <b>{esc(club.full_name)}</b>",
        "🔎 Альтернативные обозначения (OCR): "
        + (esc(", ".join(club.aliases)) if club.aliases else "нет"),
        country_line,
        f"😀 Обычный эмодзи: {esc(club.emoji or 'нет')}",
        emblem_line,
        f"🏟 Стадион: <b>{esc(club.stadium_name or 'не указан')}</b>",
        "👤 Telegram ID менеджера: "
        + (f"<code>{club.manager_telegram_id}</code>" if club.manager_telegram_id else "не указан"),
    ]
    if club.is_archived:
        lines.append("🗄 Клуб в архиве.")
    return "\n".join(lines)


def _aliases_text(aliases: tuple[str, ...] | list[str]) -> str:
    return ", ".join(aliases)


def format_club_form(draft: dict[str, Any], *, mode: str, errors: list[str] | None = None) -> str:
    titles = {
        "create": "➕ <b>Новый клуб</b>",
        "edit": "✏️ <b>Редактирование клуба</b>",
        "rename": "🏷 <b>Переименование клуба</b>",
    }
    alias_list = draft.get("aliases") or []
    lines = [
        titles.get(mode, "🛡 <b>Клуб</b>"),
        "",
        f"📛 Полное название: <b>{esc(draft.get('full_name') or '—')}</b>",
        f"🏷 Краткое название: <b>{esc(draft.get('short_name') or '—')}</b>",
        f"🔎 Альтернативные обозначения: <b>{esc(_aliases_text(alias_list) or '—')}</b>",
    ]
    if mode != "rename":
        stadium_text = draft.get("stadium_name") or "не указан"
        code = str(draft.get("country_code") or "")
        fallback_flag = (
            flag_for_country_code(code)
            or flag_for_country_code(country_code_for_name(str(draft.get("country") or "")))
            or ""
        )
        if draft.get("premium_emoji_id"):
            library_label = draft.get("premium_emoji_name") or (
                "из библиотеки" if draft.get("emoji_library_id") else "вне библиотеки"
            )
            premium_text = (
                f"<b>{esc(library_label)}</b> "
                f"(<code>{esc(draft.get('premium_emoji_id'))}</code>)"
            )
        else:
            premium_text = (
                "<b>не назначена</b>"
                + (f" · резервный флаг страны: {esc(fallback_flag)}" if fallback_flag else "")
            )
        lines.extend(
            [
                f"🌍 Страна: <b>{esc(draft.get('country') or '—')}</b>",
                f"🔠 Код страны: <b>{esc(code or '—')}</b>",
                f"😀 Обычный эмодзи: <b>{esc(draft.get('emoji') or '—')}</b>",
                "💎 Premium-эмблема: " + premium_text,
                f"🏟 Стадион: <b>{esc(stadium_text)}</b>",
                "👤 Telegram ID менеджера: "
                + (
                    f"<code>{draft['manager_telegram_id']}</code>"
                    if draft.get("manager_telegram_id")
                    else "<b>не указан</b>"
                ),
            ]
        )
    if errors:
        lines.append("")
        lines.append("⚠️ " + "\n⚠️ ".join(esc(item) for item in errors))
    return "\n".join(lines)


def format_club_history(
    replacements: list[ReplacementRecord],
    audit: list[AuditRecord],
    total_replacements: int,
    total_audit: int,
    page: int,
    per_page: int,
) -> str:
    lines = [
        "📜 <b>История клуба</b>",
        f"Замен: <b>{total_replacements}</b> · записей аудита: <b>{total_audit}</b> · "
        f"страница {page}",
    ]
    if replacements:
        lines.extend(["", "🔄 <b>Замены клуба</b>"])
        for item in replacements:
            lines.append(
                f"• #{item.id} · сезон #{item.season_id} · слот #{item.participant_id}: "
                f"«{esc(item.old_club_name)}» → «{esc(item.new_club_name)}» · "
                f"очки: {'наследуются' if item.inherit_points else 'не наследуются'}, "
                f"результаты: {'наследуются' if item.inherit_results else 'не наследуются'}"
                + (f" · причина: {esc(item.reason)}" if item.reason else "")
            )
    if audit:
        lines.extend(["", "🧾 <b>Изменения</b>"])
        per_audit_page = max(1, per_page // 2)
        start = (page - 1) * per_audit_page
        for item in audit[start : start + per_audit_page]:
            lines.append(
                f"• {esc(item.created_at.strftime('%d.%m.%Y %H:%M'))} UTC · "
                f"{esc(item.summary)}"
            )
    if not replacements and not audit:
        lines.extend(["", "История изменений пока пуста."])
    return "\n".join(lines)


def format_replacement_history(
    records: list[ReplacementRecord], total: int, page: int, per_page: int
) -> str:
    lines = [
        "🔄 <b>История замен клубов</b>",
        f"{page_info(page, per_page, total)}",
        "",
    ]
    if not records:
        lines.append("Замен пока не было.")
    for item in records:
        lines.append(
            f"• #{item.id} · сезон #{item.season_id} · слот #{item.participant_id} · "
            f"«{esc(item.old_club_name)}» → «{esc(item.new_club_name)}» · "
            f"очки: {'да' if item.inherit_points else 'нет'}, "
            f"результаты: {'да' if item.inherit_results else 'нет'}, "
            f"старая история сохранена: {'да' if item.preserve_old_club_history else 'нет'}, "
            f"статистика игроков: {'да' if item.preserve_player_stats else 'нет'}"
            + (f" · причина: {esc(item.reason)}" if item.reason else "")
        )
    return "\n".join(lines)


def format_replacement_rules(
    *,
    old_club_name: str,
    new_club_name: str,
    season_title_text: str,
    participant_id: int,
    inherit_points: bool,
    inherit_results: bool,
) -> str:
    return "\n".join(
        [
            "🔄 <b>Замена клуба в сезоне</b>",
            "",
            f"Сезон: <b>{esc(season_title_text)}</b> · слот участника "
            f"<b>#{participant_id}</b>",
            f"Старый клуб: <b>{esc(old_club_name)}</b>",
            f"Новый клуб: <b>{esc(new_club_name)}</b>",
            "",
            "<b>Правила наследования</b> (нажмите, чтобы переключить):",
            f"• Очки клуба: {'✅ наследуются' if inherit_points else '❌ не наследуются'}",
            f"• Результаты матчей: {'✅ наследуются' if inherit_results else '❌ не наследуются'}",
            "",
            "История старого клуба и индивидуальная статистика игроков сохранятся; "
            "слот участника и его ID не изменятся. Старый клуб не удаляется.",
            "Подтвердите замену кнопкой ниже.",
        ]
    )


def format_stadiums_list(
    stadiums: list[StadiumRecord], total: int, page: int, per_page: int
) -> str:
    lines = [
        "🏟 <b>Стадионы</b>",
        "",
    ]
    if not stadiums:
        lines.append("Стадионов пока нет. Нажмите «➕ Добавить стадион».")
    else:
        lines.append(page_info(page, per_page, total))
        for stadium in stadiums:
            details = []
            if stadium.city:
                details.append(esc(stadium.city))
            details.append(f"клубов: {stadium.clubs_count}")
            lines.append(
                f"• #{stadium.id} <b>{esc(stadium.name)}</b> · " + " · ".join(details)
            )
    return "\n".join(lines)


def format_stadium_form(draft: dict[str, Any], *, mode: str, errors: list[str] | None = None) -> str:
    lines = [
        "➕ <b>Новый стадион</b>" if mode == "create" else "✏️ <b>Стадион</b>",
        "",
        f"🏟 Название: <b>{esc(draft.get('name') or '—')}</b>",
        f"🌍 Город: <b>{esc(draft.get('city') or '—')}</b>",
        f"🌐 Код страны: <b>{esc(draft.get('country_code') or '—')}</b>",
    ]
    if errors:
        lines.append("")
        lines.append("⚠️ " + "\n⚠️ ".join(esc(item) for item in errors))
    return "\n".join(lines)


def format_emoji_list(
    emojis: list[EmojiRecord], total: int, page: int, per_page: int
) -> str:
    lines = [
        "🎨 <b>Библиотека Premium-эмодзи</b>",
        "<i>Эмодзи можно повторно использовать в оформлении клубов.</i>",
        "",
    ]
    if not emojis:
        lines.append("Библиотека пуста. Нажмите «➕ Добавить эмодзи» и отправьте Premium-эмодзи.")
    else:
        lines.append(page_info(page, per_page, total))
        for emoji in emojis:
            lines.append(
                f"• #{emoji.id} <b>{esc(emoji.name)}</b> · ID "
                f"<code>{esc(emoji.custom_emoji_id)}</code>"
                + (f" · роль: {esc(emoji.role)}" if emoji.role else "")
                + f" · клубов: {emoji.clubs_count}"
            )
    return "\n".join(lines)


def format_emoji_card(emoji: EmojiRecord) -> str:
    return "\n".join(
        [
            f"🎨 <b>Premium-эмодзи #{emoji.id}</b>",
            "",
            f"Название: <b>{esc(emoji.name)}</b>",
            f"Роль: <b>{esc(emoji.role or 'не указана')}</b>",
            f"custom_emoji_id: <code>{esc(emoji.custom_emoji_id)}</code>",
            f"Обычный символ-заменитель: {esc(emoji.fallback_char or '—')}",
            f"Используется клубами: <b>{emoji.clubs_count}</b>",
            f"Добавлен: {esc(emoji.created_at.strftime('%d.%m.%Y %H:%M'))} UTC",
        ]
    )


def format_emoji_form(draft: dict[str, Any], *, mode: str, errors: list[str] | None = None) -> str:
    title = "➕ <b>Новый Premium-эмодзи</b>" if mode == "create" else "✏️ <b>Premium-эмодзи</b>"
    lines = [
        title,
        "",
        "Полученный Premium-эмодзи: "
        + (f"<code>{esc(draft['custom_emoji_id'])}</code>" if draft.get("custom_emoji_id") else "—"),
        f"Название: <b>{esc(draft.get('name') or '—')}</b>",
        f"Роль: <b>{esc(draft.get('role') or '—')}</b>",
    ]
    if mode == "create":
        lines.extend(
            [
                f"Символ-заменитель: {esc(draft.get('fallback_char') or '—')}",
                "",
                "Шаг 1: отправьте сообщение с Premium-эмодзи. "
                "Шаг 2: задайте название. Шаг 3: задайте роль (или «-», чтобы пропустить).",
            ]
        )
    if errors:
        lines.append("")
        lines.append("⚠️ " + "\n⚠️ ".join(esc(item) for item in errors))
    return "\n".join(lines)


def format_settings_screen(
    *,
    timezone: str,
    schema_version: int,
    seasons_count: int,
    clubs_count: int,
    stadiums_count: int,
    emojis_count: int,
    admin_count: int,
    telethon_configured: bool,
    test_channel_label: str,
    db_path_name: str,
) -> str:
    return "\n".join(
        [
            "⚙️ <b>Настройки</b>",
            "<i>Phase 03 — Schedule Engine</i>",
            "",
            f"🌍 Часовой пояс: <b>{esc(timezone)}</b>",
            f"🗄 База данных SQLite: <code>{esc(db_path_name)}</code>, "
            f"версия схемы: <b>{schema_version}</b>",
            f"👤 Администраторов: <b>{admin_count}</b>",
            f"📺 Тестовый канал: <code>{esc(test_channel_label)}</code>",
            f"💎 Telethon: <b>{'настроен' if telethon_configured else 'не настроен'}</b>",
            "",
            "📊 <b>Данные лиги</b>",
            f"• Сезонов: <b>{seasons_count}</b>",
            f"• Клубов: <b>{clubs_count}</b>",
            f"• Стадионов: <b>{stadiums_count}</b>",
            f"• Premium-эмодзи в библиотеке: <b>{emojis_count}</b>",
            "",
            "Параметры каждого сезона задаются в мастере сезона и хранятся отдельно. "
            "Секреты в интерфейсе не показываются.",
        ]
    )


def format_diagnostics_menu() -> str:
    return (
        "🔧 <b>Диагностика</b>\n\n"
        "LT League Bot · Phase 03 — Schedule Engine.\n\n"
        "Проверка публикаций Phase 01: тест Premium-эмодзи, тест шаблона "
        "и статус системы. Раздел «📅 Расписание» содержит генератор сезона, "
        "переносы, плей-офф и публикацию туров. Публикация идёт только после "
        "подтверждения и только в выбранный канал."
    )
