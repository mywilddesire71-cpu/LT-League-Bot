"""Тексты и HTML-карточки Phase 04: результаты, черновики, таблица, плей-офф, посты."""

from __future__ import annotations

import html
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime

from database.league_repositories import SeasonRecord
from database.results_records import (
    DraftOcrRecord,
    MatchFacts,
    MatchResultRecord,
    PlayoffState,
    ResultBundle,
    ResultHistoryRecord,
    ResultPublicationRecord,
    SeasonStandingsData,
    TeamStatsRecord,
)
from publishers.base import METHOD_LABELS
from services.league_models import SEASON_STATUS_LABELS, SeasonSettings, format_date, format_time
from services.playoff_logic import (
    TIE_METHOD_LABELS,
    PlayoffPreview,
    TieEvaluation,
)
from services.publishing import FormattedPublishReport
from services.result_models import (
    HALF_LABELS,
    HALVES,
    KIND_CANCELLED,
    KIND_LABELS,
    KIND_NORMAL,
    POSITION_HINTS,
    SIDE_HOME,
    SIDE_LABELS,
    SIDE_SHORT,
    SIDES,
    SOURCE_MANUAL,
    SOURCE_OCR,
    SOURCE_TECHNICAL,
    DraftPayload,
    PlayerDraft,
)
from services.result_posts import ZONE_EMOJI, round_caption
from services.results_logic import ValidationReport
from services.schedule_models import MATCH_STATUS_ICONS, MATCH_STATUS_LABELS
from services.standings import (
    StandingRow,
    criteria_title,
    format_goal_diff,
    zone_for_position,
)

FILTER_LABELS: dict[str, str] = {
    "awaiting": "⏳ Ожидают результата",
    "finished": "✅ Подтверждённые",
    "all": "📋 Все матчи",
}
SOURCE_LABELS: dict[str, str] = {
    SOURCE_OCR: "OCR по скриншотам",
    SOURCE_MANUAL: "ручной ввод",
    SOURCE_TECHNICAL: "технический результат",
}
HISTORY_ACTION_LABELS: dict[str, str] = {
    "confirmed": "подтверждение",
    "technical_confirmed": "техрезультат",
    "technical_note": "примечание",
    "edited": "исправление",
    "cancelled": "отмена",
    "playoff_outcome": "плей-офф",
}
PHOTO_SOURCE_LABELS: dict[str, str] = {"photo": "фото", "document": "файл"}


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def _fmt_dt(value: datetime | None) -> str:
    if value is None:
        return "—"
    return value.strftime("%d.%m.%Y %H:%M")


def _num(value: float | int | None, suffix: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:g}{suffix}"
    return f"{value}{suffix}"


def _score(value: int | None) -> str:
    return "—" if value is None else str(value)


def _facts_headline(facts: MatchFacts) -> str:
    return f"«{esc(facts.home_label or 'Хозяева')}» — «{esc(facts.away_label or 'Гости')}»"


def _status_text(status: str) -> str:
    icon = MATCH_STATUS_ICONS.get(status, "•")
    label = MATCH_STATUS_LABELS.get(status, status)
    return f"{icon} {esc(label)}"


def _round_caption(facts: MatchFacts) -> str:
    return round_caption(facts.round_number, facts.round_title, stage=facts.stage)


def _location_line(facts: MatchFacts) -> str:
    date_text = format_date(facts.match_date)
    time_text = format_time(facts.start_time)
    parts = [f"📅 {date_text} {time_text}"]
    stadium = ", ".join(part for part in (facts.stadium_name, facts.stadium_city) if part)
    if stadium:
        parts.append(f"🏟 {esc(stadium)}")
    return " · ".join(parts)


def _warnings_block(title: str, items: Iterable[str], *, icon: str = "⚠️") -> list[str]:
    cleaned: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in cleaned:
            cleaned.append(text)
    if not cleaned:
        return []
    lines = ["", f"{icon} <b>{esc(title)}</b>"]
    lines.extend(f"• {esc(text)}" for text in cleaned)
    return lines


# --- Список сезонов и матчей --------------------------------------------------


def format_results_seasons(
    seasons: Sequence[SeasonRecord], page: int, pages: int, total: int
) -> str:
    lines = [
        "⚽ <b>Результаты</b>",
        "",
        "Выберите сезон: загрузите скриншоты таймов или введите результат вручную.",
    ]
    if not seasons:
        lines.extend(["", "Сезонов пока нет. Создайте сезон в разделе «🏆 Сезоны»."])
        return "\n".join(lines)
    for season in seasons:
        status = SEASON_STATUS_LABELS.get(season.status, season.status)
        lines.append(
            f"\n• №{season.number} «{esc(season.name)}» · {esc(status)} · "
            f"команд: {season.settings.clubs_count}"
        )
    lines.extend(["", f"Страница {page} из {pages} · всего сезонов: {total}"])
    return "\n".join(lines)


def format_season_overview(
    season: SeasonRecord,
    facts: Sequence[MatchFacts],
    results_by_match: Mapping[int, MatchResultRecord],
    draft_match_ids: set[int],
) -> str:
    status = SEASON_STATUS_LABELS.get(season.status, season.status)
    awaiting = 0
    finished = 0
    other = 0
    for item in facts:
        if item.match_id in results_by_match or item.status in ("finished", "cancelled"):
            finished += 1
        elif item.status == "awaiting_result":
            awaiting += 1
        else:
            other += 1
    drafts = sum(1 for item in facts if item.match_id in draft_match_ids)
    lines = [
        f"⚽ <b>Результаты</b> · сезон №{season.number} «{esc(season.name)}»",
        f"Статус сезона: {esc(status)} · матчей в текущем расписании: <b>{len(facts)}</b>",
        "",
        f"⏳ Ожидают результата: <b>{awaiting}</b>",
        f"✅ Подтверждено результатов: <b>{finished}</b>",
        f"📝 Черновиков: <b>{drafts}</b>",
    ]
    if other:
        lines.append(f"🕒 Ещё не переведены в ожидание результата: <b>{other}</b>")
    if not facts:
        lines.append(
            "\nВ текущем расписании сезона нет матчей. Сгенерируйте расписание в разделе "
            "«📅 Расписание»."
        )
    else:
        lines.extend(
            [
                "",
                "Выберите матч в списке: можно загрузить скриншоты обоих таймов (OCR), "
                "ввести результат вручную, оформить техрезультат или исправить подтверждённый.",
            ]
        )
    return "\n".join(lines)


def format_rounds_screen(
    season: SeasonRecord,
    rounds: Sequence[tuple[int, int]],
    page: int,
    pages: int,
) -> str:
    lines = [
        f"⚽ <b>Результаты по турам</b> · сезон №{season.number} «{esc(season.name)}»",
        f"Страница {page} из {pages}",
        "",
    ]
    if not rounds:
        lines.append("В текущем расписании сезона нет туров с матчами.")
        return "\n".join(lines)
    for round_number, count in rounds:
        lines.append(f"• Тур {round_number} — матчей: {count}")
    lines.extend(["", "Выберите тур, чтобы открыть его матчи."])
    return "\n".join(lines)


def format_match_list(
    season: SeasonRecord,
    facts: Sequence[MatchFacts],
    results_by_match: Mapping[int, MatchResultRecord],
    drafts: Mapping[int, int],
    filter_key: str,
    page: int,
    pages: int,
    total: int,
) -> str:
    title = FILTER_LABELS.get(filter_key, "")
    if not title and filter_key.startswith("r~"):
        title = f"🗂 Тур {filter_key[2:]}"
    if not title:
        title = FILTER_LABELS["all"]
    lines = [
        f"⚽ <b>Результаты</b> · сезон №{season.number} «{esc(season.name)}»",
        f"<b>{esc(title)}</b> · страница {page} из {pages} · матчей: {total}",
        "",
    ]
    if not facts:
        lines.append("Матчей с выбранным фильтром нет.")
    for item in facts:
        result = results_by_match.get(item.match_id)
        draft_revision = drafts.get(item.match_id)
        bits = [f"#{item.match_id}", _round_caption(item), f"{format_date(item.match_date)}"]
        if result is not None:
            if result.kind == KIND_CANCELLED:
                state = "🚫 отменён"
            else:
                state = f"✅ {_score(result.home_score)}:{_score(result.away_score)}"
                if result.kind != KIND_NORMAL:
                    state += " (тех.)"
        elif item.status == "awaiting_result":
            state = "⏳ ожидает результата"
        else:
            state = _status_text(item.status)
        if draft_revision is not None:
            state += f" · 📝 черновик (рев. {draft_revision})"
        lines.append(f"• {' · '.join(bits)}\n  {_facts_headline(item)} — {esc(state)}")
    return "\n".join(lines)


# --- Карточка матча -----------------------------------------------------------


def format_match_card(
    facts: MatchFacts,
    *,
    result: MatchResultRecord | None,
    draft_revision: int | None,
    draft_source: str | None = None,
) -> str:
    lines = [
        f"⚽ <b>{_facts_headline(facts)}</b>",
        f"{esc(_round_caption(facts))} · {_location_line(facts)}",
    ]
    if result is not None:
        if result.kind == KIND_CANCELLED:
            lines.append("Матч отменён.")
        else:
            suffix = "" if result.kind == KIND_NORMAL else " (технический)"
            lines.append(f"<b>Счёт {_score(result.home_score)}:{_score(result.away_score)}</b>{suffix}")
    else:
        lines.append("Результат ещё не подтверждён.")
    if draft_revision is not None:
        lines.append("Есть черновик.")
    return "\n".join(lines)


# --- Подтверждённый результат -------------------------------------------------


def _team_stats_from_bundle(
    bundle: ResultBundle, half: int
) -> tuple[TeamStatsRecord | None, TeamStatsRecord | None]:
    return bundle.team_stat(half, SIDE_HOME), bundle.team_stat(half, "away")


def _team_stats_line(
    half: int,
    home_stats: TeamStatsRecord | None,
    away_stats: TeamStatsRecord | None,
    home_label: str,
    away_label: str,
) -> str | None:
    if home_stats is None and away_stats is None:
        return None
    if (
        (home_stats is None or (home_stats.possession is None and home_stats.shots is None and home_stats.shots_on_target is None and not home_stats.mvp_name))
        and (away_stats is None or (away_stats.possession is None and away_stats.shots is None and away_stats.shots_on_target is None and not away_stats.mvp_name))
    ):
        return None
    h = home_stats
    a = away_stats
    empty = TeamStatsRecord(half=half, side=SIDE_HOME)
    h = h or empty
    a = a or TeamStatsRecord(half=half, side="away")
    parts = [
        f"владение {_num(h.possession, '%')}:{_num(a.possession, '%')}",
        f"удары {_num(h.shots)}:{_num(a.shots)}",
        f"в створ {_num(h.shots_on_target)}:{_num(a.shots_on_target)}",
    ]
    mvps = [f"{name} ({label})" for name, label in ((h.mvp_name, home_label), (a.mvp_name, away_label)) if name]
    if mvps:
        parts.append("MVP: " + ", ".join(mvps))
    return f"📈 {HALF_LABELS.get(half, 'Весь матч')}: " + " · ".join(parts)


def _bundle_player_line(player, half_rows: Sequence) -> str:
    by_half = {item.half: item for item in half_rows}
    parts: list[str] = []
    for half in HALVES:
        row = by_half.get(half)
        if row is None:
            continue
        parts.append(
            f"{half}т: {_score(row.goals)}+{_score(row.assists)}+{_score(row.saves)}"
        )
    position = (player.position or "").strip() or "позиция не указана"
    line = (
        f"• {esc(player.nickname)} | {esc(position)} | "
        f"{player.goals}+{player.assists}+{player.saves}"
    )
    if parts:
        line += " · " + "; ".join(parts)
    return line


def format_result_card(
    facts: MatchFacts,
    bundle: ResultBundle,
    *,
    title: str = "✅ Подтверждённый результат",
    warnings: Sequence[str] = (),
    publication: ResultPublicationRecord | None = None,
) -> str:
    result = bundle.result
    lines = [
        f"<b>{esc(title)}</b> · матч #{facts.match_id} · {esc(_round_caption(facts))}",
        _facts_headline(facts),
        _location_line(facts),
        "",
    ]
    if result.kind == KIND_CANCELLED:
        lines.append("🚫 <b>Матч отменён</b> — счёт и очки не начисляются.")
    else:
        kind_suffix = "" if result.kind == KIND_NORMAL else f" · {esc(KIND_LABELS.get(result.kind, result.kind))}"
        lines.append(
            f"Итог: <b>{_score(result.home_score)}:{_score(result.away_score)}</b>{kind_suffix}"
        )
        if bundle.halves:
            half_bits = []
            for half in sorted(bundle.halves, key=lambda item: item.half):
                label = HALF_LABELS.get(half.half, f"{half.half}-й тайм")
                text = f"{label} {half.home_score}:{half.away_score}"
                if half.left_side:
                    name = facts.home_label if half.left_side == SIDE_HOME else facts.away_label
                    text += f" (слева «{name}»)"
                half_bits.append(text)
            lines.append("Таймы: " + " · ".join(half_bits))
    lines.append(
        f"Тип: {esc(KIND_LABELS.get(result.kind, result.kind))} · источник: "
        f"{esc(SOURCE_LABELS.get(result.source, result.source))} · подтвердил: "
        f"<code>{result.confirmed_by}</code> · {_fmt_dt(result.confirmed_at)}"
    )

    if bundle.result.kind == KIND_NORMAL:
        home_name = facts.home_label or "Хозяева"
        away_name = facts.away_label or "Гости"
        stats_lines: list[str] = []
        for half in (0, *HALVES):
            home_stats, away_stats = _team_stats_from_bundle(bundle, half)
            line = _team_stats_line(half, home_stats, away_stats, home_name, away_name)
            if line:
                stats_lines.append(esc(line))
        if stats_lines:
            lines.append("")
            lines.append("<b>Командная статистика</b>")
            lines.extend(stats_lines)

        halves_by_player: dict[str, list] = {}
        for item in bundle.player_halves:
            halves_by_player.setdefault(item.player_key, []).append(item)
        lines.append("")
        lines.append("<b>Игроки и статистика</b>")
        any_players = False
        for side in SIDES:
            players = bundle.players_for(side)
            if not players:
                continue
            any_players = True
            label = home_name if side == SIDE_HOME else away_name
            lines.append(f"👥 <b>{esc(label)}</b> ({SIDE_LABELS[side].lower()}):")
            for player in players:
                lines.append(_bundle_player_line(player, halves_by_player.get(player.player_key, ())))
        if not any_players:
            lines.append("— индивидуальная статистика не вводилась (не придумывается).")
        if bundle.substitutions:
            lines.append("<b>Замены</b>")
            for sub in bundle.substitutions:
                label = home_name if sub.team_side == SIDE_HOME else away_name
                lines.append(
                    f"🔁 {sub.half}-й тайм · {esc(label)}: {esc(sub.player_out)} → {esc(sub.player_in)}"
                )
    if bundle.ocr:
        lines.append("")
        ocr_bits = []
        for item in bundle.ocr:
            kind = PHOTO_SOURCE_LABELS.get(item.source_kind, item.source_kind)
            ocr_bits.append(
                f"{HALF_LABELS.get(item.half, str(item.half))}: {esc(kind)}, "
                f"{esc(item.engine or 'движок')}, {item.duration_ms} мс"
            )
        lines.append("📷 OCR: " + " · ".join(ocr_bits))
    if publication is not None:
        lines.append(
            f"📤 Публикация в канал: {esc(publication.status)} · "
            f"{esc(METHOD_LABELS.get(publication.method, publication.method))}"
            + (f" · сообщение {publication.message_id}" if publication.message_id else "")
            + (f" · ошибка: {esc(publication.error)}" if publication.error else "")
        )
    lines.extend(_warnings_block("Предупреждения", warnings))
    return "\n".join(lines)


# --- Черновик и редактор ------------------------------------------------------


def _rating_text(payload: DraftPayload, player: PlayerDraft) -> str:
    row = payload.ratings.get("players", {}).get(player.key)
    if row is None:
        return ""
    value = row["value"]
    manual = " (вручную)" if player.key in payload.rating_overrides else ""
    mvp = " · 👑 MVP" if payload.ratings.get("mvp") == player.key else ""
    return f" · <b>{value // 10}.{value % 10}</b>{manual}{mvp}"


def _draft_player_line(player: PlayerDraft) -> str:
    position = player.position.strip() or "позиция не указана"
    extra: list[str] = []
    if player.half_stats:
        parts: list[str] = []
        for half in HALVES:
            values = player.half_stats.get(str(half))
            if not isinstance(values, dict):
                continue
            parts.append(
                f"{half}т: {_score(values.get('goals'))}+{_score(values.get('assists'))}+"
                f"{_score(values.get('saves'))}"
            )
        if parts:
            extra.append("; ".join(parts))
    pos_by_half = player.position_by_half
    if pos_by_half and len(set(pos_by_half.values())) > 1:
        extra.append(
            "позиции по таймам: "
            + ", ".join(f"{half}т — {esc(pos)}" for half, pos in sorted(pos_by_half.items()))
        )
    active_halves = [half for half in HALVES if half in player.halves]
    if active_halves and set(active_halves) != set(HALVES):
        extra.append("таймы: " + ", ".join(f"{half}т" for half in active_halves))
    line = (
        f"• {esc(player.nickname)} | {esc(position)} | "
        f"{player.goals}+{player.assists}+{player.saves}"
    )
    if extra:
        line += " · " + " · ".join(extra)
    return line


def _draft_team_stats_line(
    payload: DraftPayload, half: int, home_label: str, away_label: str
) -> str | None:
    home_stats = payload.get_team_stat(half, SIDE_HOME)
    away_stats = payload.get_team_stat(half, "away")
    if home_stats is None and away_stats is None:
        return None

    def has_values(item) -> bool:
        return item is not None and (
            item.possession is not None
            or item.shots is not None
            or item.shots_on_target is not None
            or bool(item.mvp_name)
        )

    if not has_values(home_stats) and not has_values(away_stats):
        return None
    h = home_stats
    a = away_stats
    parts = [
        f"владение {_num(h.possession if h else None, '%')}:"
        f"{_num(a.possession if a else None, '%')}",
        f"удары {_num(h.shots if h else None)}:{_num(a.shots if a else None)}",
        f"в створ {_num(h.shots_on_target if h else None)}:"
        f"{_num(a.shots_on_target if a else None)}",
    ]
    mvps = []
    if h is not None and h.mvp_name:
        mvps.append(f"{h.mvp_name} ({home_label})")
    if a is not None and a.mvp_name:
        mvps.append(f"{a.mvp_name} ({away_label})")
    if mvps:
        parts.append("MVP: " + ", ".join(esc(name) for name in mvps))
    return f"📈 {HALF_LABELS.get(half, 'Весь матч')}: " + " · ".join(parts)


def _draft_score_lines(payload: DraftPayload) -> list[str]:
    home_label = payload.home_label or "Хозяева"
    away_label = payload.away_label or "Гости"
    lines: list[str] = []
    for half in HALVES:
        half_draft = payload.half(half)
        text = f"{HALF_LABELS[half]}: <b>{_score(half_draft.home_score)}:{_score(half_draft.away_score)}</b>"
        if half_draft.left_side == SIDE_HOME:
            text += f" (слева «{esc(home_label)}»)"
        elif half_draft.left_side == "away":
            text += f" (слева «{esc(away_label)}»)"
        else:
            text += " (сторона на скриншоте не определена)"
        lines.append(text)
    total_home, total_away = payload.total_score()
    lines.append(f"Итог: <b>{_score(total_home)}:{_score(total_away)}</b>")
    return lines


def format_draft_preview(
    facts: MatchFacts,
    payload: DraftPayload,
    report: ValidationReport,
    *,
    source: str = SOURCE_MANUAL,
    revision: int | None = None,
    edit_result_id: int | None = None,
    draft_ocr: Sequence[DraftOcrRecord] = (),
    title: str = "📝 Черновик результата",
    show_notes: bool = True,
) -> str:
    home_label = facts.home_label or payload.home_label or "Хозяева"
    away_label = facts.away_label or payload.away_label or "Гости"
    lines = [
        f"<b>{esc(title)}</b> · матч #{facts.match_id} · {esc(_round_caption(facts))}",
        f"«{esc(home_label)}» — «{esc(away_label)}»",
        _location_line(facts),
        f"Источник: {esc(SOURCE_LABELS.get(source, source))}"
        + (f" · ревизия черновика: {revision}" if revision is not None else ""),
    ]
    if edit_result_id is not None:
        lines.append(
            f"✏️ Режим исправления подтверждённого результата #{edit_result_id}: после "
            "подтверждения изменения попадут в историю."
        )
    lines.append("")
    lines.append("<b>Счёт</b>")
    lines.extend(_draft_score_lines(payload))
    lines.extend(_warnings_block("Ошибки — подтвердить нельзя", report.errors, icon="❌"))

    lines.append("")
    lines.append("<b>Командная статистика по таймам</b>")
    stats_lines: list[str] = []
    for half in (0, *HALVES):
        line = _draft_team_stats_line(payload, half, home_label, away_label)
        if line:
            stats_lines.append(line)
    lines.extend(stats_lines or ["— командная статистика не заполнена."])

    lines.append("")
    lines.append("<b>Игроки</b>")
    any_players = False
    for side in SIDES:
        players = payload.players_for(side)
        label = home_label if side == SIDE_HOME else away_label
        if not players:
            continue
        any_players = True
        lines.append(
            f"👥 <b>{esc(label)}</b> ({SIDE_LABELS[side].lower()}) · игроков: {len(players)}:"
        )
        for player in players:
            lines.append(_draft_player_line(player) + _rating_text(payload, player))
    if not any_players:
        lines.append(
            "— игроков нет. Добавьте вручную или загрузите составы текстом "
            f"(позиции: {', '.join(POSITION_HINTS)})."
        )
    if payload.ratings.get("ties") and not payload.ratings.get("mvp"):
        lines.append("⚠️ Лидеры равны по неокруглённой оценке. Выберите MVP в редакторе.")
    if payload.substitutions:
        lines.append("")
        lines.append("<b>Замены</b>")
        for sub in payload.substitutions:
            label = home_label if sub.team_side == SIDE_HOME else away_label
            lines.append(
                f"🔁 {sub.half}-й тайм · {esc(label)}: {esc(sub.player_out)} → {esc(sub.player_in)}"
            )

    if draft_ocr:
        lines.append("")
        ocr_bits = []
        for item in sorted(draft_ocr, key=lambda value: value.half):
            kind = PHOTO_SOURCE_LABELS.get(item.source_kind, item.source_kind)
            ocr_bits.append(
                f"{HALF_LABELS.get(item.half, str(item.half))}: {esc(kind)}, "
                f"{esc(item.engine or 'движок')}, {item.duration_ms} мс"
            )
        lines.append("📷 OCR-скриншоты: " + " · ".join(ocr_bits))

    warnings: list[str] = []
    for item in list(payload.notes if show_notes else []) + list(report.warnings):
        text = str(item).strip()
        if text and text not in warnings and text not in report.errors:
            warnings.append(text)
    lines.extend(_warnings_block("Предупреждения — проверьте перед подтверждением", warnings))
    if report.ok and not warnings:
        lines.extend(["", "✅ Ошибок и предупреждений валидации нет."])
    return "\n".join(lines)


def format_waiting_input(title: str, hint: str) -> str:
    return (
        f"✏️ <b>{esc(title)}</b>\n\n"
        f"{esc(hint)}\n\n"
        "Отправьте значение одним сообщением или нажмите «❌ Отмена»."
    )


def format_upload_screen(
    facts: MatchFacts,
    draft_ocr: Sequence[DraftOcrRecord],
    *,
    has_draft: bool,
    notice: str = "",
) -> str:
    lines = [
        "📷 <b>Загрузка скриншотов (OCR)</b>",
        f"Матч #{facts.match_id} · {esc(_round_caption(facts))} · {_facts_headline(facts)}",
        "",
        "Отправьте скриншот каждого тайма отдельным фото или файлом (PNG/JPG/WEBP/BMP, до 10 МБ).",
        "Можно загрузить один тайм, проверить его и затем второй.",
        "",
    ]
    by_half = {item.half: item for item in draft_ocr}
    for half in HALVES:
        record = by_half.get(half)
        if record is None:
            lines.append(f"• {HALF_LABELS[half]}: не загружен")
            continue
        parsed = record.parsed or {}
        if parsed.get("left_side") in SIDES:
            left = parsed["left_side"]
            name = facts.home_label if left == SIDE_HOME else facts.away_label
            lines.append(
                f"• {HALF_LABELS[half]}: распознан, слева «{esc(name)}» · "
                f"{record.duration_ms} мс · {esc(record.engine or 'движок')}"
            )
        else:
            left_abbr = str(parsed.get("left_abbreviation", "") or "?")
            right_abbr = str(parsed.get("right_abbreviation", "") or "?")
            lines.append(
                f"• {HALF_LABELS[half]}: ⚠️ нужно выбрать сторону "
                f"(слева «{esc(left_abbr)}», справа «{esc(right_abbr)}»)"
            )
    if has_draft:
        lines.extend(["", "📝 Черновик сохранён — можно открыть редактор и проверить данные."])
    if notice:
        lines.extend(["", esc(notice)])
    return "\n".join(lines)


def format_side_choice(
    facts: MatchFacts,
    half: int,
    parsed: Mapping[str, object],
    *,
    side_message: str = "",
) -> str:
    left_abbr = str(parsed.get("left_abbreviation", "") or "?")
    right_abbr = str(parsed.get("right_abbreviation", "") or "?")
    left_score = _score(parsed.get("left_score") if isinstance(parsed.get("left_score"), int) else None)
    right_score = _score(parsed.get("right_score") if isinstance(parsed.get("right_score"), int) else None)
    lines = [
        f"❓ <b>{HALF_LABELS[half]}: кто слева на скриншоте?</b>",
        f"Матч: «{esc(facts.home_label)}» (хозяева) — «{esc(facts.away_label)}» (гости).",
        f"На скриншоте: слева «{esc(left_abbr)}» — справа «{esc(right_abbr)}», "
        f"счёт слева:направо {left_score}:{right_score}.",
    ]
    if side_message:
        lines.extend(["", f"⚠️ {esc(side_message)}"])
    lines.extend(
        [
            "",
            "Сокращения не совпали с командами однозначно. Автоматически стороны "
            "не угадываются: выберите, кто слева, или замените скриншот.",
        ]
    )
    return "\n".join(lines)


def format_players_list(
    payload: DraftPayload,
    page: int,
    pages: int,
    total: int,
    *,
    players: Sequence[PlayerDraft] | None = None,
) -> str:
    home_label = payload.home_label or "Хозяева"
    away_label = payload.away_label or "Гости"
    lines = [
        "🧑 <b>Игроки черновика</b>",
        f"Страница {page} из {pages} · всего записей: {total}",
        "",
        "Выберите игрока, чтобы изменить никнейм, позицию, голы, ассисты, сейвы, "
        "команду, объединить или удалить запись.",
        "",
    ]
    for side in SIDES:
        all_players = payload.players_for(side)
        label = home_label if side == SIDE_HOME else away_label
        lines.append(f"<b>{esc(label)}</b> ({SIDE_SHORT[side]}): {len(all_players)}")
    if players:
        lines.append("")
        for player in players:
            team = home_label if player.team_side == SIDE_HOME else away_label
            lines.append(
                f"• {esc(player.nickname)} · {esc(team)} · "
                f"{esc(player.position.strip() or 'позиция не указана')} · "
                f"{player.goals}+{player.assists}+{player.saves}"
            )
    elif total == 0:
        lines.extend(["", "Игроков пока нет — нажмите «➕ Добавить игрока»."])
    return "\n".join(lines)


def format_player_card(payload: DraftPayload, player: PlayerDraft) -> str:
    home_label = payload.home_label or "Хозяева"
    away_label = payload.away_label or "Гости"
    team = home_label if player.team_side == SIDE_HOME else away_label
    lines = [
        f"👤 <b>Игрок: {esc(player.nickname)}</b>",
        f"Команда: «{esc(team)}» ({SIDE_LABELS[player.team_side].lower()})",
        f"Позиция: {esc(player.position.strip() or 'не указана')}",
        f"Голы: <b>{player.goals}</b> · Ассисты: <b>{player.assists}</b> · Сейвы: <b>{player.saves}</b>",
    ]
    if rating := _rating_text(payload, player):
        lines.append("Оценка" + rating)
    active = [half for half in HALVES if half in player.halves]
    if active:
        lines.append("Таймы участия: " + ", ".join(f"{half}-й" for half in active))
    if player.position_by_half and len(set(player.position_by_half.values())) > 1:
        lines.append(
            "Позиции по таймам: "
            + ", ".join(f"{half}т — {esc(pos)}" for half, pos in sorted(player.position_by_half.items()))
        )
    if player.half_stats:
        bits: list[str] = []
        for half in HALVES:
            values = player.half_stats.get(str(half))
            if not isinstance(values, dict):
                continue
            bits.append(
                f"{half}т — {_score(values.get('goals'))}+{_score(values.get('assists'))}+"
                f"{_score(values.get('saves'))}"
            )
        if bits:
            lines.append("По таймам: " + "; ".join(bits))
    if player.confidence < 1.0:
        lines.append(f"Уверенность OCR: {player.confidence:g}")
    if player.note:
        note_labels = {"manual": "добавлен вручную", "lineup": "добавлен из состава", "merged": "объединённая запись"}
        lines.append("Примечание: " + note_labels.get(player.note, esc(player.note)))
    return "\n".join(lines)


def format_merge_picker(
    payload: DraftPayload, player: PlayerDraft, candidates: Sequence[PlayerDraft]
) -> str:
    team = payload.home_label if player.team_side == SIDE_HOME else payload.away_label
    lines = [
        f"🔗 <b>Объединить запись «{esc(player.nickname)}»</b>",
        f"Команда: «{esc(team or 'Хозяева')}». Объединение возможно только внутри одной команды.",
        "",
        "Выберите вторую запись (её статистика и разбивка по таймам будут добавлены к текущей, "
        "а сама запись удалена):",
    ]
    if not candidates:
        lines.extend(["", "Других записей в этой команде нет."])
    for item in candidates:
        lines.append(
            f"• {esc(item.nickname)} | {esc(item.position or 'позиция не указана')} | "
            f"{item.goals}+{item.assists}+{item.saves}"
        )
    return "\n".join(lines)


def format_delete_player_confirm(payload: DraftPayload, player: PlayerDraft) -> str:
    return (
        f"🗑 <b>Удалить игрока «{esc(player.nickname)}»?</b>\n\n"
        f"Запись: {esc(player.position or 'позиция не указана')} | "
        f"{player.goals}+{player.assists}+{player.saves}. "
        "Игрок и его статистика будут удалены из черновика."
    )


def format_discard_confirm(facts: MatchFacts, revision: int | None) -> str:
    return (
        "🗑 <b>Удалить черновик результата?</b>\n\n"
        f"Матч #{facts.match_id} · {_facts_headline(facts)}"
        + (f" · ревизия {revision}" if revision is not None else "")
        + "\n\nЧерновик и его OCR-данные будут удалены. Подтверждённый результат не затрагивается."
    )


def format_discard_done(facts: MatchFacts) -> str:
    return (
        "🗑 Черновик результата удалён.\n\n"
        f"Матч #{facts.match_id} · {_facts_headline(facts)}"
    )


def format_confirm_screen(
    facts: MatchFacts,
    payload: DraftPayload,
    report: ValidationReport,
    *,
    source: str,
    revision: int | None,
    edit_result_id: int | None,
    draft_ocr: Sequence[DraftOcrRecord] = (),
) -> str:
    preview = format_draft_preview(
        facts,
        payload,
        report,
        source=source,
        revision=revision,
        edit_result_id=edit_result_id,
        draft_ocr=draft_ocr,
        title="✅ Подтверждение результата",
    )
    lines = [preview, ""]
    if report.errors:
        lines.append("❌ <b>Подтвердить нельзя:</b> исправьте ошибки в редакторе.")
    elif report.warnings:
        lines.append(
            "⚠️ <b>Есть предупреждения.</b> Проверьте их и подтвердите осознанно — "
            "данные не будут выдумываться или исправляться автоматически."
        )
    else:
        lines.append("После подтверждения результат попадёт в таблицу и станет доступен для постов.")
    return "\n".join(lines)


# --- Техрезультаты, отмена результата, история -------------------------------


def format_tech_screen(facts: MatchFacts, *, has_draft: bool = False) -> str:
    draft_line = "Сохранённый черновик будет удалён. " if has_draft else ""
    return "\n".join(
        [
            "🛠 <b>Технический результат</b>",
            f"Матч #{facts.match_id} · {_round_caption(facts)} · {_facts_headline(facts)}",
            "",
            f"• {esc(KIND_LABELS['technical_home_loss'])} — победа гостей без статистики.",
            f"• {esc(KIND_LABELS['technical_away_loss'])} — победа хозяев без статистики.",
            f"• {esc(KIND_LABELS['cancelled'])} — матч без счёта, очки в таблице не начисляются.",
            "",
            draft_line + "Индивидуальная статистика игроков не создаётся.",
        ]
    )


def format_tech_confirm(facts: MatchFacts, kind: str) -> str:
    return (
        "⚠️ <b>Подтвердите технический результат</b>\n\n"
        f"Матч #{facts.match_id} · {_round_caption(facts)} · {_facts_headline(facts)}\n"
        f"Тип: <b>{esc(KIND_LABELS.get(kind, kind))}</b>\n\n"
        "Индивидуальная статистика игроков не придумывается. "
        "Существующий черновик будет удалён, при необходимости результат можно будет отменить."
    )


def format_cancel_result_confirm(facts: MatchFacts, result: MatchResultRecord) -> str:
    if result.kind == KIND_NORMAL:
        score_text = f"Текущий счёт: {_score(result.home_score)}:{_score(result.away_score)}."
    else:
        score_text = f"Тип: {KIND_LABELS.get(result.kind, result.kind)}."
    return (
        "🗑 <b>Отменить подтверждённый результат?</b>\n\n"
        f"Матч #{facts.match_id} · {_facts_headline(facts)}\n{score_text}\n\n"
        "Результат исчезнет из таблицы, матч вернётся в статус «Ожидает результата», "
        "запись останется в истории. В плей-офф связанные пары и продвижение победителей "
        "автоматически не меняются."
    )


def format_history_list(
    facts: MatchFacts, records: Sequence[ResultHistoryRecord], *, limit: int = 10
) -> str:
    lines = [
        "🕘 <b>История изменений результата</b>",
        f"Матч #{facts.match_id} · {_facts_headline(facts)}",
        "",
    ]
    if not records:
        lines.append("История пока пуста.")
    for item in records[:limit]:
        label = HISTORY_ACTION_LABELS.get(item.action, item.action)
        lines.append(
            f"• {_fmt_dt(item.created_at)} · <i>{esc(label)}</i> · {esc(item.summary)}"
        )
    return "\n".join(lines)


# --- Посты канала и трансфермаркет -------------------------------------------


def format_posts_panel(
    facts: MatchFacts,
    bundle: ResultBundle,
    message_text: str,
    *,
    premium_count: int,
    formatting_count: int,
    channel_id: str,
    publication: ResultPublicationRecord | None = None,
    preview_warning: str | None = None,
) -> str:
    lines = [
        "📤 <b>Пост результата в выбранный канал</b>",
        f"Матч #{facts.match_id} · {_facts_headline(facts)}",
        f"Канал: только <code>{esc(channel_id)}</code> · "
        f"Premium-эмодзи: {premium_count} · форматирование: {formatting_count}",
        "",
        "<b>Текст поста:</b>",
        f"<pre>{esc(message_text)}</pre>",
    ]
    if preview_warning:
        lines.append(f"⚠️ {esc(preview_warning)}")
    if publication is not None:
        lines.append(
            f"Последняя публикация: {esc(publication.status)} · "
            f"{esc(METHOD_LABELS.get(publication.method, publication.method))}"
            + (f" · сообщение {publication.message_id}" if publication.message_id else "")
            + (f" · ошибка: {esc(publication.error)}" if publication.error else "")
        )
    lines.extend(
        [
            "",
            "Публикация выполняется только после отдельного подтверждения и только в выбранный канал. "
            "Текст для трансфермаркета отправляется администратору для копирования и не публикуется.",
        ]
    )
    return "\n".join(lines)


def format_channel_confirm(
    facts: MatchFacts,
    message_text: str,
    *,
    method: str,
    channel_id: str,
    premium_count: int,
    formatting_count: int,
) -> str:
    return "\n".join(
        [
            "⚠️ <b>Подтвердите публикацию результата</b>",
            f"Матч #{facts.match_id} · {_facts_headline(facts)}",
            f"Способ: <b>{esc(METHOD_LABELS.get(method, method))}</b> · канал: "
            f"только <code>{esc(channel_id)}</code>",
            f"Premium-эмодзи: {premium_count} · форматирование: {formatting_count}",
            "",
            f"<pre>{esc(message_text)}</pre>",
            "",
            "Сверьте оформление в отдельном нативном предпросмотре. "
            "Сообщение уйдёт в канал только после нажатия «✅ Опубликовать».",
        ]
    )


def format_publish_report(report: FormattedPublishReport, *, title: str) -> str:
    outcome = report.outcome
    lines = [
        f"📤 <b>{esc(title)}</b>",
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


def format_transfermarkt_panel(facts: MatchFacts, text: str) -> str:
    return "\n".join(
        [
            "🛒 <b>Текст для трансфермаркета</b>",
            f"Матч #{facts.match_id} · {_facts_headline(facts)}",
            "",
            f"<pre>{esc(text)}</pre>",
            "",
            "Текст отправлен отдельным сообщением — скопируйте его вручную. "
            "Автоматически он никуда не публикуется.",
        ]
    )


def format_operation_error(text: str) -> str:
    return "⚠️ <b>Операция не выполнена</b>\n\n" + esc(text)


# --- Турнирная таблица --------------------------------------------------------


def format_standings_seasons(
    seasons: Sequence[SeasonRecord], page: int, pages: int, total: int
) -> str:
    lines = [
        "📊 <b>Таблица</b>",
        "",
        "Таблица считается автоматически по подтверждённым результатам регулярного этапа.",
        "Выберите сезон:",
    ]
    if not seasons:
        lines.extend(["", "Сезонов пока нет. Создайте сезон в разделе «🏆 Сезоны»."])
        return "\n".join(lines)
    for season in seasons:
        status = SEASON_STATUS_LABELS.get(season.status, season.status)
        lines.append(
            f"\n• №{season.number} «{esc(season.name)}» · {esc(status)} · "
            f"очки: победа {season.settings.points_win}, ничья {season.settings.points_draw}, "
            f"поражение {season.settings.points_loss}"
        )
    lines.extend(["", f"Страница {page} из {pages} · всего сезонов: {total}"])
    return "\n".join(lines)


def format_standings_screen(
    season: SeasonRecord,
    data: SeasonStandingsData,
    rows: Sequence[StandingRow],
    *,
    criteria: Sequence[str],
    through_round: int | None,
) -> str:
    settings: SeasonSettings = season.settings
    lines = [
        f"📊 <b>Турнирная таблица лиги</b> · сезон №{season.number} «{esc(season.name)}»",
    ]
    if through_round is None:
        lines.append("Срез: <b>текущая таблица</b> (все подтверждённые результаты регулярки)")
    else:
        lines.append(f"Срез: <b>после {through_round}-го тура</b> (только подтверждённые результаты)")
    lines.append(f"Сортировка: <b>{esc(criteria_title(criteria))}</b>")
    lines.append(
        f"Очки: победа {settings.points_win} · ничья {settings.points_draw} · "
        f"поражение {settings.points_loss} · плей-офф: {settings.playoff_teams} команд"
    )
    if data.version_id is None:
        lines.extend(["", "У сезона нет текущей версии расписания — таблица пуста."])
        return "\n".join(lines)
    confirmed = max(0, data.total_regular_matches - data.unconfirmed_regular)
    lines.append(
        f"Матчей регулярки: {data.total_regular_matches} · подтверждено: {confirmed} · "
        f"не подтверждено: {data.unconfirmed_regular}"
    )
    if data.unconfirmed_regular:
        lines.append("⚠️ Таблица предварительная: часть результатов регулярки ещё не подтверждена.")
    if season.status != "finished" and through_round is None:
        lines.append("ℹ️ Показана текущая таблица; итоговые места фиксируются после завершения регулярки.")
    lines.append("")
    if not rows:
        lines.append("В сезоне нет активных участников — таблица пуста.")
        return "\n".join(lines)
    lines.append("<pre>№  Клуб                 И  В  Н  П   З  Пр   РГ  О</pre>")
    for row in rows:
        zone = zone_for_position(row.position, settings)
        zone_icon = ZONE_EMOJI.get(zone, "•")
        lines.append(
            f"{zone_icon} {row.position}. «{esc(row.flag)}» <b>{esc(row.label)}</b> — "
            f"<b>{row.points} очк.</b> | {format_goal_diff(row.goal_diff)} · "
            f"И {row.played} · В {row.wins} · Н {row.draws} · П {row.losses} · "
            f"З {row.goals_for} · Пр {row.goals_against}"
        )
    lines.extend(
        [
            "",
            "Зоны: 🟩 — прямой выход в плей-офф · 🟨 — выход в плей-офф · 🟥 — вылет. "
            "Матчи плей-офф в таблицу не входят.",
        ]
    )
    return "\n".join(lines)


def format_standings_post_preview(
    message_text: str,
    *,
    round_number: int | None,
    premium_count: int,
    formatting_count: int,
    preview_warning: str | None = None,
) -> str:
    title = f"после {round_number}-го тура" if round_number else "текущая таблица"
    lines = [
        "👁 <b>Предпросмотр поста турнирной таблицы</b>",
        f"Срез: {esc(title)} · Premium-эмодзи: {premium_count} · форматирование: {formatting_count}",
        "",
        f"<pre>{esc(message_text)}</pre>",
    ]
    if preview_warning:
        lines.append(f"⚠️ {esc(preview_warning)}")
    lines.extend(
        [
            "",
            "Публикация — только после отдельного подтверждения и только в выбранный канал "
            ". Автопубликация по расписанию не запускается.",
        ]
    )
    return "\n".join(lines)


def format_standings_post_confirm(
    message_text: str,
    *,
    round_number: int | None,
    method: str,
    channel_id: str,
    premium_count: int,
    formatting_count: int,
) -> str:
    title = f"после {round_number}-го тура" if round_number else "текущая"
    return "\n".join(
        [
            "⚠️ <b>Подтвердите публикацию таблицы</b>",
            f"Срез: {esc(title)} · способ: <b>{esc(METHOD_LABELS.get(method, method))}</b>",
            f"Канал: только <code>{esc(channel_id)}</code> · Premium-эмодзи: {premium_count} · "
            f"форматирование: {formatting_count}",
            "",
            f"<pre>{esc(message_text)}</pre>",
            "",
            "Сообщение уйдёт в канал только после нажатия «✅ Опубликовать».",
        ]
    )


# --- Плей-офф -----------------------------------------------------------------


def format_playoff_overview(
    season: SeasonRecord,
    state: PlayoffState,
    preview: PlayoffPreview,
    evaluations: Mapping[int, TieEvaluation],
    names: Mapping[int, str],
) -> str:
    settings = season.settings
    lines = [
        f"🏆 <b>Плей-офф</b> · сезон №{season.number} «{esc(season.name)}»",
        f"Сетка строится существующим Schedule Engine · команд в плей-офф: {settings.playoff_teams}",
    ]
    if state.version_id is None:
        lines.extend(["", "У сезона нет текущей версии расписания — сначала сгенерируйте расписание."])
        return "\n".join(lines)
    if state.unconfirmed_regular:
        lines.append(
            f"⚠️ В регулярке не подтверждено матчей: {state.unconfirmed_regular}. "
            "Итоговые места не окончательные."
        )
    if preview.warnings:
        lines.extend(_warnings_block("Замечания к заполнению сетки", preview.warnings))

    lines.extend(["", "<b>Итоговые места регулярного этапа</b>"])
    if state.standings:
        for row in state.standings[: max(settings.playoff_teams, 1)]:
            lines.append(
                f"{row.position}. {esc(row.label)} — {row.points} очк. "
                f"(разница {format_goal_diff(row.goal_diff)})"
            )
    else:
        lines.append("— участников нет.")

    lines.extend(["", "<b>Предпросмотр заполнения сетки</b>"])
    if preview.assignments:
        for item in preview.assignments:
            side_label = "хозяева" if item.side == "home" else "гости"
            lines.append(
                f"• Пара #{item.tie_id} ({side_label}): место №{item.seed} → {esc(item.label)}"
            )
    else:
        lines.append("• Новых сеяных слотов для заполнения нет.")

    lines.extend(["", "<b>Пары плей-офф</b>"])
    if not state.ties:
        lines.append(
            "Пар плей-офф в текущем расписании нет. Сформируйте плей-офф в разделе "
            "«📅 Расписание → 🏆 Плей-офф»."
        )
        return "\n".join(lines)
    for tie in state.ties:
        evaluation = evaluations.get(tie.id)
        home_name = names.get(tie.home_participant_id or 0, "не определён")
        away_name = names.get(tie.away_participant_id or 0, "не определён")
        if evaluation is None:
            status = "нет данных"
        elif evaluation.decided and evaluation.winner_participant_id is not None:
            winner = names.get(evaluation.winner_participant_id, f"слот #{evaluation.winner_participant_id}")
            status = f"победитель: {winner} ({TIE_METHOD_LABELS.get(evaluation.method or '', evaluation.method or '')})"
        elif evaluation.needs_decision:
            status = "равенство — нужно решение"
        else:
            status = evaluation.pending_reason or "ожидает результатов"
        lines.append(
            f"• «{esc(tie.title)}»: {esc(home_name)} — {esc(away_name)} · "
            f"сумма {evaluation.home_total if evaluation else 0}:{evaluation.away_total if evaluation else 0} · "
            f"{esc(status)}"
        )
    return "\n".join(lines)


def format_seed_confirm(preview: PlayoffPreview) -> str:
    lines = [
        "🌱 <b>Заполнить сетку плей-офф по итогам регулярки?</b>",
        "",
        "Будут заполнены только пустые сеяные слоты; уже сыгранные матчи и занятые слоты не меняются.",
    ]
    if preview.unconfirmed_regular:
        lines.append(
            f"⚠️ В регулярке не подтверждено матчей: {preview.unconfirmed_regular} — "
            "заполнение будет отклонено до подтверждения всех результатов."
        )
    if preview.assignments:
        lines.append("")
        for item in preview.assignments:
            side_label = "хозяева" if item.side == "home" else "гости"
            lines.append(
                f"• Пара #{item.tie_id} ({side_label}): место №{item.seed} → {esc(item.label)}"
            )
    else:
        lines.append("\n• Новых сеяных слотов для заполнения нет.")
    lines.extend(_warnings_block("Замечания", preview.warnings))
    return "\n".join(lines)


def format_operation_result(
    title: str, messages: Sequence[str], warnings: Sequence[str] = ()
) -> str:
    lines = [f"<b>{esc(title)}</b>", ""]
    if messages:
        lines.extend(f"• {esc(item)}" for item in messages)
    else:
        lines.append("Действий не выполнено.")
    lines.extend(_warnings_block("Предупреждения", warnings))
    return "\n".join(lines)


def format_tie_card(
    tie,
    evaluation: TieEvaluation,
    names: Mapping[int, str],
    *,
    outcome_exists: bool = False,
) -> str:
    home_name = names.get(evaluation.home_participant_id or 0, "не определён")
    away_name = names.get(evaluation.away_participant_id or 0, "не определён")
    lines = [
        f"🏆 <b>Пара «{esc(tie.title)}»</b>",
        f"Участники: «{esc(home_name)}» (хозяева пары) — «{esc(away_name)}» (гости пары)",
        f"Матчей в паре: {evaluation.legs_total} · результаты подтверждены: {evaluation.legs_finished}",
        "",
        "<b>Матчи пары</b>",
    ]
    if evaluation.leg_lines:
        lines.extend(f"• {esc(item)}" for item in evaluation.leg_lines)
    else:
        lines.append("• В паре нет матчей — проверьте сетку.")
    lines.extend(["", f"Общий счёт пары: <b>{evaluation.home_total}:{evaluation.away_total}</b>"])
    if evaluation.legs_total != 1:
        lines.append("Двухматчевая пара: учитывается сумма голов; выездной гол не применяется.")
    lines.append("")
    if evaluation.decided and evaluation.winner_participant_id is not None:
        winner = names.get(evaluation.winner_participant_id, f"слот #{evaluation.winner_participant_id}")
        method = TIE_METHOD_LABELS.get(evaluation.method or "", evaluation.method or "")
        lines.append(f"✅ Победитель: <b>{esc(winner)}</b> ({esc(method)})")
        if outcome_exists:
            lines.append("Решение зафиксировано в playoff_tie_outcomes.")
        else:
            lines.append("Итог определён по сумме матчей — зафиксируйте его перед продвижением.")
    elif evaluation.needs_decision:
        lines.append(f"⚠️ {esc(evaluation.pending_reason)}")
    else:
        lines.append(f"⏳ {esc(evaluation.pending_reason or 'Ожидаются результаты матчей пары.')}")
    return "\n".join(lines)


def format_method_choice(
    tie,
    evaluation: TieEvaluation,
    names: Mapping[int, str],
    *,
    winner_participant_id: int,
) -> str:
    home_name = names.get(evaluation.home_participant_id or 0, "не определён")
    away_name = names.get(evaluation.away_participant_id or 0, "не определён")
    winner = names.get(winner_participant_id, f"слот #{winner_participant_id}")
    return "\n".join(
        [
            "🥅 <b>Как определён победитель пары?</b>",
            "",
            f"Пара «{esc(tie.title)}»: «{esc(home_name)}» — «{esc(away_name)}»",
            f"Общий счёт пары: <b>{evaluation.home_total}:{evaluation.away_total}</b> "
            "(равенство — выездной гол не применяется)",
            f"Выбранный победитель: <b>{esc(winner)}</b>",
            "",
            "Выберите способ определения победителя. Решение будет зафиксировано только "
            "после отдельного подтверждения.",
        ]
    )


def format_outcome_confirm(
    tie,
    evaluation: TieEvaluation,
    names: Mapping[int, str],
    *,
    winner_participant_id: int,
    method: str,
    note: str = "",
) -> str:
    home_name = names.get(evaluation.home_participant_id or 0, "не определён")
    away_name = names.get(evaluation.away_participant_id or 0, "не определён")
    winner = names.get(winner_participant_id, f"слот #{winner_participant_id}")
    lines = [
        "⚠️ <b>Подтвердите победителя пары</b>",
        "",
        f"Пара «{esc(tie.title)}»: «{esc(home_name)}» — «{esc(away_name)}»",
        f"Общий счёт пары: <b>{evaluation.home_total}:{evaluation.away_total}</b>",
        f"Победитель: <b>{esc(winner)}</b>",
        f"Способ: <b>{esc(TIE_METHOD_LABELS.get(method, method))}</b>",
    ]
    if note:
        lines.append(f"Примечание: {esc(note)}")
    lines.extend(
        [
            "",
            "Выездной гол не применяется. Победитель будет продвинут в следующую пару только "
            "отдельным действием «Продвинуть победителей».",
        ]
    )
    return "\n".join(lines)


def format_aggregate_confirm(
    tie, evaluation: TieEvaluation, names: Mapping[int, str]
) -> str:
    winner_id = evaluation.winner_participant_id or 0
    winner = names.get(winner_id, f"слот #{winner_id}")
    home_name = names.get(evaluation.home_participant_id or 0, "не определён")
    away_name = names.get(evaluation.away_participant_id or 0, "не определён")
    return (
        "⚠️ <b>Зафиксировать итог пары по сумме матчей?</b>\n\n"
        f"Пара «{esc(tie.title)}»: «{esc(home_name)}» — «{esc(away_name)}»\n"
        f"Общий счёт: <b>{evaluation.home_total}:{evaluation.away_total}</b>\n"
        f"Победитель: <b>{esc(winner)}</b> (по сумме двух матчей)\n\n"
        "После фиксации победителя можно продвинуть в следующую пару."
    )


def format_advance_confirm(
    evaluations: Mapping[int, TieEvaluation],
    ties: Sequence,
    names: Mapping[int, str],
) -> str:
    lines = ["⬆️ <b>Продвинуть победителей пар?</b>", ""]
    ready = []
    for tie in ties:
        evaluation = evaluations.get(tie.id)
        if evaluation is None or not evaluation.decided or evaluation.winner_participant_id is None:
            continue
        ready.append(
            f"• «{esc(tie.title)}» → "
            f"{esc(names.get(evaluation.winner_participant_id, 'слот #' + str(evaluation.winner_participant_id)))}"
        )
    if ready:
        lines.extend(ready)
    else:
        lines.append("• Пока нет пар с определённым победителем.")
    lines.extend(
        [
            "",
            "Занятые слоты следующих пар автоматически не перезаписываются: если слот уже занят "
            "другим участником, он останется без изменений. Сыгранные матчи не меняются.",
        ]
    )
    return "\n".join(lines)


__all__ = [
    "FILTER_LABELS",
    "HISTORY_ACTION_LABELS",
    "SOURCE_LABELS",
    "esc",
    "format_advance_confirm",
    "format_aggregate_confirm",
    "format_cancel_result_confirm",
    "format_channel_confirm",
    "format_confirm_screen",
    "format_delete_player_confirm",
    "format_discard_confirm",
    "format_discard_done",
    "format_draft_preview",
    "format_history_list",
    "format_match_card",
    "format_match_list",
    "format_merge_picker",
    "format_method_choice",
    "format_operation_error",
    "format_operation_result",
    "format_outcome_confirm",
    "format_playoff_overview",
    "format_player_card",
    "format_players_list",
    "format_posts_panel",
    "format_publish_report",
    "format_result_card",
    "format_results_seasons",
    "format_rounds_screen",
    "format_season_overview",
    "format_seed_confirm",
    "format_side_choice",
    "format_standings_post_confirm",
    "format_standings_post_preview",
    "format_standings_screen",
    "format_standings_seasons",
    "format_tech_confirm",
    "format_tech_screen",
    "format_tie_card",
    "format_transfermarkt_panel",
    "format_upload_screen",
    "format_waiting_input",
]
