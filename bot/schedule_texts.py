"""Тексты и HTML-карточки Phase 03: расписание, матчи, переносы, плей-офф."""

from __future__ import annotations

import html
from datetime import date
from zoneinfo import ZoneInfo

from database.league_repositories import ParticipantRecord, SeasonRecord
from database.schedule_records import (
    ScheduleHistoryRecord,
    ScheduleMatchRecord,
    ScheduleOverview,
    ScheduleRoundRecord,
    ScheduleVersionRecord,
)
from database.schedule_repo_core import PlayoffPlan
from publishers.base import METHOD_LABELS
from services.league_models import (
    SEASON_STATUS_LABELS,
    SeasonSettings,
    format_date,
    format_time,
    format_weekdays,
)
from services.publishing import FormattedPublishReport
from services.schedule_models import (
    MATCH_STATUS_ICONS,
    MATCH_STATUS_LABELS,
    MATCH_STATUSES,
    SCHEDULE_CHANGE_ACTIONS,
    ChangePreview,
    MatchChange,
    format_match_change,
)


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def format_settings_block(settings: SeasonSettings, version: ScheduleVersionRecord | None = None) -> str:
    reserve = version.reserve_dates if version is not None else settings.reserve_dates
    reserve_text = ", ".join(format_date(item) for item in reserve) if reserve else "нет"
    off_text = ", ".join(format_date(item) for item in settings.off_dates) if settings.off_dates else "нет"
    lines = [
        f"• Клубов: <b>{settings.clubs_count}</b> · кругов: <b>{settings.regular_rounds}</b> · "
        f"туров регулярки: <b>{settings.total_regular_rounds}</b> · "
        f"матчей регулярки: <b>{settings.total_regular_matches}</b>",
        f"• Игровые дни: <b>{esc(format_weekdays(settings.game_weekdays))}</b> · "
        f"начало дня: <b>{esc(format_time(settings.game_day_start))}</b> · "
        f"интервал: <b>{settings.match_interval_minutes}</b> мин · "
        f"макс. в день: <b>{settings.max_matches_per_day}</b>",
        f"• Часовой пояс: <b>{esc(settings.timezone)}</b> · отпись за "
        f"<b>{settings.lineup_deadline_minutes}</b> мин до матча",
        f"• Выходные даты: {esc(off_text)}",
        f"• Резервные даты: {esc(reserve_text)}",
        f"• Плей-офф: команд <b>{settings.playoff_teams}</b>, матчей всего "
        f"<b>{settings.total_playoff_matches}</b>",
    ]
    return "\n".join(lines)


def status_text(status: str) -> str:
    return SEASON_STATUS_LABELS.get(status, status)


def format_schedule_intro() -> str:
    return (
        "📅 <b>Расписание</b>\n"
        "<i>Генерация регулярного этапа и плей-офф, просмотр по турам, датам и клубам, "
        "переносы с подтверждением, отмена последнего изменения и публикация тура.</i>\n\n"
    )


def format_schedule_menu(seasons: list[SeasonRecord]) -> str:
    if not seasons:
        return format_schedule_intro() + "Сезонов пока нет. Создайте сезон в разделе «🏆 Сезоны»."
    return format_schedule_intro() + "Выберите сезон:"


def format_match_line(match: ScheduleMatchRecord, *, with_date: bool = False) -> str:
    prefix = f"{format_date(match.match_date)} " if with_date else ""
    tie = f" · пара #{match.tie_id}" if match.tie_id else ""
    return (
        f"{match.status_icon} {prefix}{match.start_time.strftime('%H:%M')} · "
        f"{esc(match.home_label)} — {esc(match.away_label)} · "
        f"#{match.id}{tie}"
    )


def format_overview(
    season: SeasonRecord,
    overview: ScheduleOverview,
) -> str:
    settings = season.settings
    lines = [
        "📅 <b>Расписание</b>",
        f"Сезон №{season.number} «{esc(season.name)}» · статус: <b>{esc(status_text(season.status))}</b>",
        f"Старт сезона: <b>{format_date(season.start_date)}</b>",
        "",
    ]
    if overview.version is None:
        lines.append("⚠️ Расписание ещё не сгенерировано.")
        lines.append("")
        lines.append("⚙️ <b>Настройки сезона для генерации</b>")
        lines.append(format_settings_block(settings))
        return "\n".join(lines)

    version = overview.version
    status_counts = " · ".join(
        f"{MATCH_STATUS_ICONS[status]} {MATCH_STATUS_LABELS[status]}: "
        f"<b>{overview.status_counts.get(status, 0)}</b>"
        for status in MATCH_STATUSES
        if overview.status_counts.get(status, 0)
    )
    lines.extend(
        [
            f"Версия расписания: <b>v{version.version}</b>"
            + (f" · {esc(version.note)}" if version.note else ""),
            f"Туров: <b>{overview.rounds_count}</b> (регулярный: {overview.regular_rounds}, "
            f"плей-офф: {overview.playoff_rounds})",
            f"Матчей: <b>{overview.matches_count}</b> (регулярка: {overview.regular_matches}, "
            f"плей-офф: {overview.playoff_matches})",
        ]
    )
    if overview.first_date and overview.last_date:
        lines.append(
            f"Период: <b>{format_date(overview.first_date)} — {format_date(overview.last_date)}</b>"
        )
    lines.append(f"Статусы матчей: {status_counts or 'нет матчей'}")
    if overview.next_match is not None:
        lines.append(f"Ближайший матч: {format_match_line(overview.next_match, with_date=True)}")
    lines.append(
        f"Резервные даты: "
        f"{esc(', '.join(format_date(item) for item in version.reserve_dates) or 'нет')}"
    )
    lines.extend(
        [
            "",
            "⚙️ <b>Настройки сезона</b>",
            format_settings_block(settings, version),
        ]
    )
    return "\n".join(lines)


def format_rounds_list(
    rounds: list[ScheduleRoundRecord], page: int, per_page: int, total: int
) -> str:
    lines = [
        "📋 <b>Туры сезона</b>",
        "",
    ]
    if not rounds:
        lines.append("Туров нет.")
        return "\n".join(lines)
    for item in rounds:
        stage_mark = "🏆" if item.is_playoff else "📅"
        lines.append(
            f"{stage_mark} <b>{esc(item.title)}</b> · "
            f"{item.date_range_text} · матчей: {item.matches_count}"
        )
    lines.append("")
    pages = max(1, (total + per_page - 1) // per_page)
    lines.append(f"Страница {page} из {pages} · всего туров: {total}")
    return "\n".join(lines)


def format_round_card(
    season: SeasonRecord,
    round_record: ScheduleRoundRecord,
    matches: list[ScheduleMatchRecord],
) -> str:
    lines = [
        f"📋 <b>{esc(round_record.title)}</b>",
        f"Сезон №{season.number} «{esc(season.name)}» · {round_record.date_range_text}",
        "",
    ]
    current_date: date | None = None
    for item in matches:
        if item.match_date != current_date:
            current_date = item.match_date
            lines.append(f"<b>🗓 {format_date(current_date)}</b>")
        lines.append(
            f"{format_match_line(item)} · 🏟 {esc(item.stadium_name or 'стадион не назначен')}"
        )
    if not matches:
        lines.append("В туре нет матчей.")
    lines.append("")
    lines.append(
        "Нажмите на матч, чтобы открыть карточку: изменение даты, времени, "
        "стадиона и переносы."
    )
    return "\n".join(lines)


def format_day_matches(day: date, matches: list[ScheduleMatchRecord]) -> str:
    lines = [f"🗓 <b>Матчи на {format_date(day)}</b>", ""]
    if not matches:
        lines.append("На эту дату матчей нет.")
    for item in matches:
        lines.append(format_match_line(item))
    return "\n".join(lines)


def format_match_card(
    match: ScheduleMatchRecord,
    season: SeasonRecord,
    *,
    tie_title: str | None = None,
) -> str:
    settings = season.settings
    tz = ZoneInfo(match.timezone)
    deadline_local = match.lineup_deadline_at.astimezone(tz)
    lines = [
        f"⚽ <b>Матч #{match.id}</b>",
        f"Сезон №{season.number} «{esc(season.name)}»",
        "",
        f"Тур: <b>{match.round_number}</b> · стадия: <b>{esc(match.stage_code)}</b>"
        + (f" · пара #{match.tie_id}" if match.tie_id else "")
        + (f" · матч пары {match.leg_number}" if match.leg_number else ""),
    ]
    if tie_title:
        lines.append(f"Пара: <b>{esc(tie_title)}</b>")
    lines.extend(
        [
            f"Дата: <b>{format_date(match.match_date)}</b> · время: "
            f"<b>{match.start_time.strftime('%H:%M')}</b> ({esc(match.timezone)})",
            f"Статус: {match.status_icon} <b>{esc(match.status_label)}</b>",
            f"Хозяева: <b>{esc(match.home_label)}</b>"
            + (" 💎" if match.home_premium_emoji_id else ""),
            f"Гости: <b>{esc(match.away_label)}</b>"
            + (" 💎" if match.away_premium_emoji_id else ""),
            f"Стадион: <b>{esc(match.stadium_name or 'не назначен')}</b>",
            "",
            f"🕘 Время начала (UTC): <code>{match.kickoff_at.strftime('%d.%m.%Y %H:%M')}</code>",
            f"⏳ Отпись: <b>{deadline_local.strftime('%d.%m.%Y %H:%M')}</b> "
            f"(за {settings.lineup_deadline_minutes} мин до начала, по {esc(match.timezone)})",
        ]
    )
    if match.original_date is not None or match.original_time is not None:
        original_date = format_date(match.original_date) if match.original_date else "—"
        original_time = (
            match.original_time.strftime("%H:%M") if match.original_time else "—"
        )
        lines.append(f"Исходно: <b>{original_date} {original_time}</b>")
    if match.is_protected:
        lines.append("")
        lines.append("🔒 Матч защищён: завершённые, ожидающие результата и отменённые матчи не изменяются.")
    return "\n".join(lines)


def format_club_picker(participants: list[ParticipantRecord], page: int, total: int) -> str:
    lines = [
        "🛡 <b>Матчи клуба</b>",
        "",
        "Выберите клуб сезона:",
    ]
    if not participants:
        lines.append("")
        lines.append("В сезоне нет активных участников.")
    return "\n".join(lines)


def format_participant_matches(
    participant: ParticipantRecord,
    matches: list[ScheduleMatchRecord],
    page: int,
    per_page: int,
    total: int,
) -> str:
    lines = [
        f"🛡 <b>{esc(participant.club_full_name)}</b> · матчи в сезоне №{participant.season_number}",
        "",
    ]
    if not matches:
        lines.append("Матчей нет.")
    for item in matches:
        lines.append(format_match_line(item, with_date=True))
    lines.append("")
    pages = max(1, (total + per_page - 1) // per_page)
    lines.append(f"Страница {page} из {pages} · всего матчей: {total}")
    return "\n".join(lines)


def format_upcoming(matches: list[ScheduleMatchRecord]) -> str:
    lines = ["⏭ <b>Ближайшие матчи</b>", ""]
    if not matches:
        lines.append("Ближайших матчей нет.")
    for item in matches:
        lines.append(format_match_line(item, with_date=True))
    return "\n".join(lines)


def format_regular_preview(
    season: SeasonRecord,
    plan: object,
    existing_version: ScheduleVersionRecord | None,
) -> str:
    rounds = plan.rounds  # type: ignore[attr-defined]
    lines = [
        "👁 <b>Предпросмотр расписания регулярного этапа</b>",
        f"Сезон №{season.number} «{esc(season.name)}»",
        "",
    ]
    if existing_version is not None:
        lines.append(
            f"⚠️ Текущая версия v{existing_version.version} будет заменена новой "
            "(старая версия сохранится в архиве). Повторная генерация возможна только "
            "до первого матча и при отсутствии завершённых матчей."
        )
        lines.append("")
    lines.extend(
        [
            f"Туров: <b>{len(rounds)}</b> · матчей: <b>{plan.match_count}</b>",  # type: ignore[attr-defined]
            f"Период: <b>{format_date(plan.first_date)} — {format_date(plan.last_date)}</b>",  # type: ignore[attr-defined]
            f"Дата начала сезона: <b>{format_date(season.start_date)}</b>",
            "",
            "⚙️ <b>Параметры</b>",
            format_settings_block(season.settings, existing_version),
            "",
            "📋 <b>Туры</b>",
        ]
    )
    if plan.first_date != season.start_date:
        lines.insert(5, f"Первый допустимый игровой день: <b>{format_date(plan.first_date)}</b>.")
    for item in rounds:
        dates = sorted({match.match_date for match in item.matches})
        period = format_date(dates[0]) if len(dates) == 1 else (
            f"{format_date(dates[0])} — {format_date(dates[-1])}"
        )
        lines.append(f"• Тур {item.round_number}: матчей {len(item.matches)} · {period}")
    lines.extend(
        [
            "",
            "Первые матчи тура 1:",
        ]
    )
    if rounds:
        for match in rounds[0].matches[:8]:
            lines.append(
                f"   {format_date(match.match_date)} {match.start_time.strftime('%H:%M')} · "
                f"{esc(match.home_label)} — {esc(match.away_label)}"
            )
    lines.extend(
        [
            "",
            "Нажмите «✅ Сгенерировать», чтобы сохранить расписание. "
            "До подтверждения ничего не записывается.",
        ]
    )
    return "\n".join(lines)


def _format_change_line(change: MatchChange) -> str:
    suffix = f" · {esc(change.note)}" if change.note else ""
    if change.note and change.old_date == change.new_date and change.old_time == change.new_time:
        return (
            f"• #{change.match_id} {esc(change.home_label)} — {esc(change.away_label)}: "
            f"{format_date(change.new_date)} {change.new_time.strftime('%H:%M')}{suffix}"
        )
    return (
        f"• #{change.match_id} {esc(change.home_label)} — {esc(change.away_label)}: "
        f"{format_match_change(change)} · {esc(MATCH_STATUS_LABELS.get(change.old_status, change.old_status))}"
        f" → {esc(MATCH_STATUS_LABELS.get(change.new_status, change.new_status))}{suffix}"
    )


def format_change_preview(preview: ChangePreview, *, max_lines: int = 20) -> str:
    lines = [
        f"👁 <b>{esc(preview.title)}</b>",
        "",
        f"Описание: {esc(preview.summary)}",
        f"Затронуто матчей: <b>{preview.affected_count}</b>",
    ]
    if preview.protected_count:
        lines.append(f"Защищённых матчей (не изменяются): <b>{preview.protected_count}</b>")
    lines.append("")
    if preview.changes:
        lines.append("📋 <b>Было → станет</b>")
        for change in preview.changes[:max_lines]:
            lines.append(_format_change_line(change))
        if len(preview.changes) > max_lines:
            lines.append(f"…и ещё {len(preview.changes) - max_lines} матчей.")
        lines.append("")
    if preview.blocked:
        lines.append("🚫 <b>Применение невозможно</b>")
        for item in preview.blocked:
            lines.append(f"• {esc(item)}")
        lines.append("")
    if preview.conflicts:
        lines.append("⚠️ <b>Обнаружены конфликты</b>")
        for item in preview.conflicts[:15]:
            lines.append(f"• {esc(item)}")
        if len(preview.conflicts) > 15:
            lines.append(f"…и ещё {len(preview.conflicts) - 15} конфликтов.")
        lines.append("")
    if not preview.changes and not preview.blocked and not preview.conflicts:
        lines.append("Изменений нет.")
        lines.append("")
    if preview.can_apply:
        notes = preview.extra.get("notes") if preview.extra else None
        if isinstance(notes, list) and notes:
            for note in notes:
                lines.append(esc(note))
            lines.append("")
        lines.append(
            ("Нажмите «✅ Подтвердить», чтобы обменять слоты. "
             if preview.action == "match_times_swapped"
             else "Нажмите «✅ Применить», чтобы сохранить изменения в расписании. ") +
            "До подтверждения ничего не меняется."
        )
    else:
        lines.append("Исправьте конфликты или вернитесь назад.")
    return "\n".join(lines)


def format_shift_screen(season: SeasonRecord, delta_days: int, from_date: date | None) -> str:
    lines = [
        "⏩ <b>Сдвиг оставшейся части сезона</b>",
        f"Сезон №{season.number} «{esc(season.name)}»",
        "",
        f"Сдвиг: <b>{delta_days:+d}</b> игровых дн."
        if delta_days
        else "Сдвиг: <b>0</b> игровых дн.",
        f"С даты: <b>{format_date(from_date) if from_date else 'первый доступный матч'}</b>",
        "",
        "Будущие (запланированные и перенесённые) матчи сдвигаются на указанное число "
        "игровых дней; выходные, резервные дни и даты вне игровых дней недели пропускаются. "
        "Завершённые, ожидающие результата и отменённые матчи не изменяются.",
    ]
    return "\n".join(lines)


def format_interval_screen(season: SeasonRecord) -> str:
    return "\n".join(
        [
            "⏱ <b>Изменение интервала между будущими матчами</b>",
            f"Сезон №{season.number} «{esc(season.name)}»",
            "",
            f"Текущий интервал: <b>{season.settings.match_interval_minutes}</b> мин.",
            "Выберите новый интервал или введите своё значение. Время первого матча каждого "
            "игрового дня сохраняется, остальные матчи пересчитываются с новым интервалом; "
            "время отписи пересчитывается автоматически.",
        ]
    )


def format_start_time_screen(season: SeasonRecord) -> str:
    return "\n".join(
        [
            "🕖 <b>Изменение времени начала игрового дня</b>",
            f"Сезон №{season.number} «{esc(season.name)}»",
            "",
            f"Текущее время начала: <b>{esc(format_time(season.settings.game_day_start))}</b>.",
            "Выберите новое время или введите своё значение. Все будущие матчи каждого "
            "игрового дня сдвигаются на ту же разницу; время отписи пересчитывается.",
        ]
    )


def format_reserve_picker(
    match_or_round: str, reserve_dates: tuple[date, ...]
) -> str:
    lines = [
        f"📌 <b>Перенос на резервный день</b> · {esc(match_or_round)}",
        "",
    ]
    if not reserve_dates:
        lines.append(
            "В версии расписания нет резервных дат. Добавьте резервные даты в настройках "
            "сезона до генерации или укажите их при работе с сезоном."
        )
    else:
        lines.append("Выберите резервную дату:")
    return "\n".join(lines)


def format_history_list(
    entries: list[ScheduleHistoryRecord], page: int, total: int, per_page: int, season: SeasonRecord
) -> str:
    lines = [
        "🕘 <b>История изменений расписания</b>",
        f"Сезон №{season.number} «{esc(season.name)}»",
        "",
    ]
    if not entries:
        lines.append("Изменений пока нет.")
        return "\n".join(lines)
    for entry in entries:
        label = SCHEDULE_CHANGE_ACTIONS.get(entry.action, entry.action)
        status_bits: list[str] = []
        if entry.is_undone:
            status_bits.append("↩️ отменено")
        elif entry.undoable:
            status_bits.append("↩️ можно отменить")
        else:
            status_bits.append("🔒 не отменяется")
        lines.append(
            f"<b>#{entry.id}</b> · {entry.created_at.astimezone(ZoneInfo(season.settings.timezone)).strftime('%d.%m.%Y %H:%M')} · "
            f"<b>{esc(label)}</b> · матчей: {entry.matches_count} · {' · '.join(status_bits)}"
        )
        lines.append(f"   {esc(entry.summary)}")
    pages = max(1, (total + per_page - 1) // per_page)
    lines.append("")
    lines.append(f"Страница {page} из {pages} · всего записей: {total}")
    return "\n".join(lines)


def format_undo_screen(entry: ScheduleHistoryRecord, problem: str) -> str:
    lines = [
        "↩️ <b>Отмена последнего изменения расписания</b>",
        "",
        f"Изменение: <b>#{entry.id}</b> · "
        f"{esc(SCHEDULE_CHANGE_ACTIONS.get(entry.action, entry.action))}",
        f"Описание: {esc(entry.summary)}",
        f"Затронуто матчей: <b>{entry.matches_count}</b>",
        "",
    ]
    if problem:
        lines.append(f"🚫 <b>Отмена сейчас невозможна:</b> {esc(problem)}")
    else:
        lines.append(
            "Матчи будут возвращены к состоянию до этого изменения, время отписи "
            "пересчитается. На экране подтверждения будут показаны старые и новые даты."
        )
    return "\n".join(lines)


def format_undo_result(entry: ScheduleHistoryRecord, max_lines: int = 20) -> str:
    lines = [
        "✅ <b>Изменение расписания отменено</b>",
        f"Запись отмены: <b>#{entry.id}</b>",
        f"Описание: {esc(entry.summary)}",
        f"Восстановлено матчей: <b>{entry.matches_count}</b>",
        "",
    ]
    for raw in entry.changes[:max_lines]:
        old_date = str(raw.get("old_date", ""))
        old_time = str(raw.get("old_time", ""))
        new_date = str(raw.get("new_date", ""))
        new_time = str(raw.get("new_time", ""))
        try:
            old_text = f"{format_date(date.fromisoformat(old_date))} {old_time}"
            new_text = f"{format_date(date.fromisoformat(new_date))} {new_time}"
        except ValueError:
            old_text, new_text = old_date, new_date
        lines.append(
            f"• #{raw.get('match_id')} {esc(raw.get('home_label', ''))} — "
            f"{esc(raw.get('away_label', ''))}: {old_text} → {new_text}"
        )
    if len(entry.changes) > max_lines:
        lines.append(f"…и ещё {len(entry.changes) - max_lines} матчей.")
    return "\n".join(lines)


def format_operation_result(entry: ScheduleHistoryRecord, max_lines: int = 20) -> str:
    lines = [
        "✅ <b>Изменение применено</b>",
        f"Запись истории: <b>#{entry.id}</b> · "
        f"{esc(SCHEDULE_CHANGE_ACTIONS.get(entry.action, entry.action))}",
        f"Описание: {esc(entry.summary)}",
        f"Изменено матчей: <b>{entry.matches_count}</b>",
        "",
    ]
    for raw in entry.changes[:max_lines]:
        old_date = str(raw.get("old_date", ""))
        old_time = str(raw.get("old_time", ""))
        new_date = str(raw.get("new_date", ""))
        new_time = str(raw.get("new_time", ""))
        try:
            old_text = f"{format_date(date.fromisoformat(old_date))} {old_time}"
            new_text = f"{format_date(date.fromisoformat(new_date))} {new_time}"
        except ValueError:
            old_text, new_text = old_date, new_date
        lines.append(
            f"• #{raw.get('match_id')} {esc(raw.get('home_label', ''))} — "
            f"{esc(raw.get('away_label', ''))}: {old_text} → {new_text}"
        )
    if len(entry.changes) > max_lines:
        lines.append(f"…и ещё {len(entry.changes) - max_lines} матчей.")
    lines.append("")
    lines.append("Время отписи пересчитано. Изменение можно отменить кнопкой "
                 "«↩️ Отменить последнее изменение».")
    return "\n".join(lines)


def format_all_matches_screen(
    season: SeasonRecord,
    matches: list[ScheduleMatchRecord],
    page: int,
    per_page: int,
    total: int,
) -> str:
    lines = [
        "📜 <b>Весь сезон</b>",
        f"Сезон №{season.number} «{esc(season.name)}» · всего матчей: <b>{total}</b>",
        "",
    ]
    if not matches:
        lines.append("Матчей нет.")
    else:
        lines.append("Выберите матч кнопкой ниже, чтобы открыть карточку.")
    pages = max(1, (total + per_page - 1) // per_page)
    lines.extend(["", f"Страница {page} из {pages}"])
    return "\n".join(lines)


def format_dates_list(
    season: SeasonRecord,
    counts: dict[date, int],
    page_dates: list[date],
    page: int,
    pages: int,
    total: int,
) -> str:
    lines = [
        "🗓 <b>Матчи по датам</b>",
        f"Сезон №{season.number} «{esc(season.name)}» · игровых дат: <b>{total}</b>",
        "",
    ]
    if not page_dates:
        lines.append("В расписании нет дат с матчами.")
    for day in page_dates:
        lines.append(f"• <b>{format_date(day)}</b> — матчей: {counts.get(day, 0)}")
    lines.extend(["", f"Страница {page} из {pages}"])
    return "\n".join(lines)


def format_calendar_screen(
    season: SeasonRecord,
    year: int,
    month: int,
    counts: dict[date, int] | None,
) -> str:
    lines = [
        "📆 <b>Календарь матчей</b>",
        f"Сезон №{season.number} «{esc(season.name)}» · {month:02d}.{year}",
        "",
        "Нажмите на день, чтобы увидеть матчи. Стрелки переключают месяцы и годы.",
    ]
    if counts:
        month_total = sum(
            count
            for day, count in counts.items()
            if day.year == year and day.month == month
        )
        lines.append(f"Матчей в этом месяце: <b>{month_total}</b>")
    lines.append("Число с точкой (например, «12·3») — количество матчей в день.")
    return "\n".join(lines)


def format_calendar_pick(
    title: str,
    *,
    year: int,
    month: int,
    current: date | None = None,
) -> str:
    lines = [
        f"📅 <b>{esc(title)}</b>",
        f"Месяц: <b>{month:02d}.{year}</b>",
    ]
    if current is not None:
        lines.append(f"Сейчас выбрано: <b>{format_date(current)}</b>")
    lines.extend(["", "Выберите новую дату в календаре или вернитесь назад."])
    return "\n".join(lines)


def format_playoff_preview(
    season: SeasonRecord,
    plan: PlayoffPlan,
    stage_dates: dict[str, date],
) -> str:
    lines = [
        "🏆 <b>Сетка плей-офф — предварительное расписание</b>",
        f"Сезон №{season.number} «{esc(season.name)}»",
        "",
        f"Команд в плей-офф: <b>{plan.settings.playoff_teams}</b> · "
        f"матчей всего: <b>{plan.bracket.match_count}</b>",
        "Резервные даты: "
        + (
            esc(", ".join(format_date(item) for item in plan.reserve_dates))
            if plan.reserve_dates
            else "нет (задаются в настройках сезона до генерации)"
        ),
    ]
    if plan.has_existing:
        lines.append(
            "♻️ Существующая сетка плей-офф будет заменена новой после подтверждения "
            "(если матчи плей-офф ещё не завершены и не защищены)."
        )
    lines.append("")
    lines.append(
        "Участники обозначены местами и победителями предыдущих стадий: результаты "
        "не выдумываются. Даты стадий выбираются календарём; участников можно будет "
        "заполнить позже (интерфейс автозаполнения подготовлен)."
    )
    lines.append("")
    for stage in plan.bracket.stages:
        stage_date = stage_dates.get(stage.code)
        legs_text = "2 матча на пару (дома и в гостях)" if stage.legs == 2 else "1 матч"
        lines.append(
            f"🏆 <b>{esc(stage.title)}</b> · дата старта: "
            f"<b>{format_date(stage_date) if stage_date else 'не выбрана'}</b> · "
            f"пар: {stage.pairings_count}, {legs_text}"
        )
        for tie in plan.bracket.ties:
            if tie.stage_index != stage.index:
                continue
            lines.append(
                f"   Пара {tie.tie_index + 1}: {esc(tie.home_label)} — {esc(tie.away_label)}"
            )
        lines.append("")
    lines.append(
        "Подтвердите генерацию: матчи плей-офф получат постоянные ID, статус "
        "«Запланирован» и время отписи."
    )
    return "\n".join(lines)


def format_publish_rounds(
    rounds: list[ScheduleRoundRecord], page: int, total: int, per_page: int
) -> str:
    lines = [
        "📤 <b>Публикация расписания тура</b>",
        "",
        "Выберите тур для предпросмотра и публикации в выбранный канал:",
    ]
    if not rounds:
        lines.append("")
        lines.append("Туров нет.")
    pages = max(1, (total + per_page - 1) // per_page)
    lines.append("")
    lines.append(f"Страница {page} из {pages} · всего туров: {total}")
    return "\n".join(lines)


def format_publish_panel(
    season: SeasonRecord,
    round_record: ScheduleRoundRecord,
    matches: list[ScheduleMatchRecord],
    *,
    premium_count: int,
    formatting_count: int,
    preview_note: str | None,
) -> str:
    lines = [
        "👁 <b>Предпросмотр публикации тура</b>",
        f"Сезон №{season.number} «{esc(season.name)}» · <b>{esc(round_record.title)}</b>",
        "",
        "Нативное превью сообщения с Premium-эмблемами отправлено отдельным сообщением выше.",
        f"Матчей в туре: <b>{len(matches)}</b> · Premium-эмодзи: <b>{premium_count}</b> · "
        f"сущностей форматирования: <b>{formatting_count}</b>",
        "",
        "Публикация возможна только после подтверждения и только в выбранный канал из настроек. "
        "Автоматическая публикация и отписи не запускаются.",
    ]
    if preview_note:
        lines.extend(["", f"⚠️ {esc(preview_note)}"])
    return "\n".join(lines)


def format_publish_confirm(
    season: SeasonRecord,
    round_record: ScheduleRoundRecord,
    *,
    method: str,
    channel_id: str,
    premium_count: int,
    formatting_count: int,
    matches_count: int,
) -> str:
    return "\n".join(
        [
            "⚠️ <b>Подтверждение публикации расписания тура</b>",
            "",
            f"Сезон №{season.number} «{esc(season.name)}» · <b>{esc(round_record.title)}</b>",
            f"Матчей: <b>{matches_count}</b> · Premium-эмодзи: <b>{premium_count}</b> · "
            f"сущностей форматирования: <b>{formatting_count}</b>",
            f"Способ: <b>{esc(METHOD_LABELS.get(method, method))}</b>",
            f"Канал назначения: <code>{esc(channel_id)}</code>",
            "",
            "Нажмите «✅ Опубликовать», чтобы отправить сообщение. До подтверждения ничего "
            "не отправляется.",
        ]
    )


def format_publish_result(report: FormattedPublishReport) -> str:
    outcome = report.outcome
    lines = [
        "📤 <b>Результат публикации расписания</b>",
        "",
        f"Способ: <b>{esc(METHOD_LABELS.get(outcome.method, outcome.method))}</b>",
        f"Канал: <code>{esc(outcome.channel_id)}</code>",
    ]
    if outcome.message_id is not None:
        lines.append(f"ID сообщения: <code>{outcome.message_id}</code>")
    lines.append("")
    if not outcome.sent:
        lines.append("❌ <b>Публикация не выполнена</b>")
        lines.append(esc(outcome.error or "Telegram не принял сообщение."))
    else:
        lines.append("✅ Сообщение отправлено в выбранный канал.")
        if outcome.verification is not None and outcome.verification.ok:
            lines.append("✅ Проверка пройдена: текст, Premium-эмодзи и форматирование сохранены.")
        elif outcome.verification is not None:
            lines.append("⚠️ Проверка не пройдена:")
            lines.append(esc(outcome.verification.details))
        elif outcome.error:
            lines.append(f"⚠️ {esc(outcome.error)}")
    lines.append("")
    if report.record_id is None:
        lines.append("⚠️ Попытка не сохранена в publication_attempts.")
    else:
        lines.append(f"Попытка сохранена в publication_attempts (запись #{report.record_id}).")
    return "\n".join(lines)


def format_withdraw_confirmation(
    participant: ParticipantRecord, matches: list[ScheduleMatchRecord]
) -> str:
    lines = [
        "⚠️ <b>Снять клуб с турнира?</b>",
        "",
        f"Слот #{participant.id} · <b>{esc(participant.club_full_name)}</b> · "
        f"сезон №{participant.season_number} «{esc(participant.season_name)}».",
        "",
    ]
    if matches:
        lines.append(
            f"В расписании найдено будущих матчей клуба: <b>{len(matches)}</b>. "
            "Выберите, что сделать с ними:"
        )
        for item in matches[:15]:
            lines.append(f"• {format_match_line(item, with_date=True)}")
        if len(matches) > 15:
            lines.append(f"…и ещё {len(matches) - 15} матчей.")
        lines.extend(
            [
                "",
                "«Снять и отменить матчи» — будущие матчи получат статус «Отменён», история "
                "и завершённые матчи сохранятся. «Снять без отмены» — клуб снимается, "
                "расписание не меняется.",
            ]
        )
    else:
        lines.append(
            "Затронутых будущих матчей в расписании нет. Клуб получит статус «снят с турнира»; "
            "история, замены и данные сохранятся."
        )
    return "\n".join(lines)


def format_waiting_prompt(field: str, title: str) -> str:
    return (
        f"✍️ <b>{esc(title)}</b>\n\n"
        "Отправьте значение одним сообщением или нажмите «❌ Отмена»."
    )


def format_withdraw_done(
    participant: ParticipantRecord, cancelled_count: int
) -> str:
    lines = [
        "✅ <b>Клуб снят с турнира</b>",
        f"Слот #{participant.id} · <b>{esc(participant.club_full_name)}</b>",
    ]
    if cancelled_count:
        lines.append(f"Отменено будущих матчей: <b>{cancelled_count}</b>.")
    else:
        lines.append("Будущие матчи не отменялись.")
    lines.append("История сыгранных матчей и данные клуба сохранены.")
    return "\n".join(lines)


def format_playoff_done(overview: ScheduleOverview) -> str:
    lines = [
        "✅ <b>Плей-офф сгенерирован</b>",
        "",
        f"Матчей плей-офф: <b>{overview.playoff_matches}</b> · "
        f"туров плей-офф: <b>{overview.playoff_rounds}</b>",
    ]
    if overview.last_date:
        lines.append(f"Последний игровой день: <b>{format_date(overview.last_date)}</b>")
    return "\n".join(lines)


__all__ = [
    "esc",
    "format_all_matches_screen",
    "format_calendar_pick",
    "format_calendar_screen",
    "format_change_preview",
    "format_club_picker",
    "format_dates_list",
    "format_day_matches",
    "format_history_list",
    "format_interval_screen",
    "format_match_card",
    "format_match_line",
    "format_operation_result",
    "format_overview",
    "format_participant_matches",
    "format_playoff_done",
    "format_playoff_preview",
    "format_publish_confirm",
    "format_publish_panel",
    "format_publish_result",
    "format_publish_rounds",
    "format_regular_preview",
    "format_reserve_picker",
    "format_round_card",
    "format_rounds_list",
    "format_schedule_intro",
    "format_schedule_menu",
    "format_settings_block",
    "format_shift_screen",
    "format_start_time_screen",
    "format_undo_result",
    "format_undo_screen",
    "format_upcoming",
    "format_waiting_prompt",
    "format_withdraw_confirmation",
    "format_withdraw_done",
]
