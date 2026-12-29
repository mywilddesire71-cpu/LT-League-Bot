"""Посты Phase 04: результат матча для канала, трансфермаркет и турнирная таблица.

Все тексты формируются из подтверждённых данных (`ResultBundle`, `MatchFacts`,
строки таблицы). Публикация не выполняется здесь: канальный пост и таблица
уходят в существующий PublishingService только после отдельного подтверждения
администратора и только в TEST_CHANNEL_ID; трансфермаркет-текст показывается
администратору для копирования и никуда не публикуется автоматически.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext

from database.catalog import flag_for_country_code
from database.results_records import MatchFacts, PlayerStatsRecord, ResultBundle
from services.awards import AWARD_SLOTS, RatedAppearance
from services.entities import CUSTOM_EMOJI, Entity, FormattedMessage, utf16_len
from services.league_models import SeasonSettings
from services.rating_emojis import rating_label
from services.result_models import KIND_CANCELLED
from services.standings import STANDINGS_ZONE_EMOJI, StandingRow, format_goal_diff, standings_zones

ZONE_EMOJI = STANDINGS_ZONE_EMOJI
FALLBACK_EMBLEM = "⚽"


class PostBuildError(ValueError):
    """Пост нельзя сформировать из этих данных (понятное сообщение)."""


class _Builder:
    def __init__(self, emoji_fallbacks: Mapping[str, str] | None = None) -> None:
        self._parts: list[str] = []
        self._units = 0
        self._entities: list[Entity] = []
        self._emoji_fallbacks = emoji_fallbacks or {}

    def add(self, text: str) -> None:
        if not text:
            return
        self._parts.append(text)
        self._units += utf16_len(text)

    def add_premium(self, emoji_char: str, custom_emoji_id: str) -> None:
        emoji_char = self._emoji_fallbacks.get(custom_emoji_id) or emoji_char
        start = self._units
        self.add(emoji_char)
        self._entities.append(
            Entity(
                type=CUSTOM_EMOJI,
                offset=start,
                length=utf16_len(emoji_char),
                custom_emoji_id=custom_emoji_id,
            )
        )

    @contextmanager
    def span(self, entity_type: str) -> Iterator[None]:
        start = self._units
        yield
        if self._units > start:
            self._entities.append(Entity(entity_type, start, self._units - start))

    def add_emblem(
        self,
        *,
        premium_emoji_id: str | None,
        flag: str,
        fallback: str = "",
    ) -> bool:
        """Premium-эмблема клуба, иначе флаг, иначе резервный символ."""
        if premium_emoji_id:
            self.add_premium(FALLBACK_EMBLEM, str(premium_emoji_id))
            return True
        if flag:
            self.add(flag)
            return True
        if fallback:
            self.add(fallback)
            return True
        return False

    def build(self) -> FormattedMessage:
        return FormattedMessage(text="".join(self._parts), entities=tuple(self._entities))


def round_caption(round_number: int, round_title: str, *, stage: str = "regular") -> str:
    """Подпись стадии/тура для поста: «6-й тур» или название стадии плей-офф."""
    if stage == "playoff":
        return round_title.strip() or "Плей-офф"
    if round_number > 0:
        return f"{round_number}-й тур"
    return round_title.strip() or "Матч"


def _teams_line(builder: _Builder, bundle: ResultBundle, facts: MatchFacts) -> None:
    result = bundle.result
    if result.home_score is None or result.away_score is None:
        raise PostBuildError("У результата нет счёта — пост сформировать нельзя.")
    home_name = facts.home_full_name or facts.home_label or "Хозяева"
    away_name = facts.away_full_name or facts.away_label or "Гости"
    if builder.add_emblem(premium_emoji_id=facts.home_premium_emoji_id, flag=facts.home_flag):
        builder.add(" ")
    builder.add(f"«{home_name}» {result.home_score}:{result.away_score} «{away_name}»")
    if facts.away_premium_emoji_id or facts.away_flag:
        builder.add(" ")
        builder.add_emblem(premium_emoji_id=facts.away_premium_emoji_id, flag=facts.away_flag)


def _player_line(builder: _Builder, player: PlayerStatsRecord, emoji_id: str | None, flag: str) -> None:
    if builder.add_emblem(premium_emoji_id=emoji_id, flag=flag):
        builder.add(" ")
    builder.add(f"{player.nickname} | {player.goals}+{player.assists}+{player.saves}")


def _add_rating(builder: _Builder, value: int, rating_emojis: Mapping[int, str]) -> None:
    if emoji_id := rating_emojis.get(value):
        builder.add_premium("🔢", emoji_id)
    else:
        builder.add(rating_label(value))


def build_channel_post(
    bundle: ResultBundle,
    facts: MatchFacts,
    *,
    tournament_emoji_id: str | None = None,
    stadium_emoji_id: str | None = None,
    stadium_flag_emoji_id: str | None = None,
    emoji_fallbacks: Mapping[str, str] | None = None,
    rating_emojis: Mapping[int, str] | None = None,
    mvp_emoji_id: str | None = None,
) -> FormattedMessage:
    """Пост результата с единой цитатой для статистики обеих команд."""
    if bundle.result.kind == KIND_CANCELLED:
        raise PostBuildError("Матч отменён — пост результата не формируется.")
    if facts.match_id != bundle.result.match_id:
        raise PostBuildError("Факты матча не соответствуют результату.")
    builder = _Builder(emoji_fallbacks)
    with builder.span("bold"):
        _teams_line(builder, bundle, facts)
        builder.add("\n")
        if tournament_emoji_id:
            builder.add_premium("🌟", tournament_emoji_id)
        else:
            builder.add("🌟")
        builder.add(" ")
        builder.add(round_caption(facts.round_number, facts.round_title, stage=facts.stage))
        location_parts = [part for part in (facts.stadium_name, facts.stadium_city) if part]
        if location_parts:
            builder.add("\n")
            if stadium_emoji_id:
                builder.add_premium("🏟", stadium_emoji_id)
            else:
                builder.add("🏟")
            builder.add(" ")
            flag = flag_for_country_code(facts.stadium_country_code)
            if flag:
                if stadium_flag_emoji_id:
                    builder.add_premium(flag, stadium_flag_emoji_id)
                else:
                    builder.add(flag)
                builder.add(" ")
            builder.add(", ".join(location_parts))
    groups = [
        (players, emoji_id, flag)
        for side, emoji_id, flag in (
            ("home", facts.home_premium_emoji_id, facts.home_flag),
            ("away", facts.away_premium_emoji_id, facts.away_flag),
        )
        if (players := bundle.players_for(side))
    ]
    if groups:
        ratings = bundle.ratings.get("players", {})
        mvp_key = bundle.ratings.get("mvp")
        builder.add("\n\n")
        with builder.span("blockquote"):
            for group_index, (players, emoji_id, flag) in enumerate(groups):
                if group_index:
                    builder.add("\n\n")
                for player_index, player in enumerate(players):
                    if player_index:
                        builder.add("\n")
                    is_mvp = player.player_key == mvp_key
                    with builder.span("bold") if is_mvp else nullcontext():
                        _player_line(builder, player, emoji_id, flag)
                        if rating := ratings.get(player.player_key):
                            builder.add(" | ")
                            _add_rating(builder, rating["value"], rating_emojis or {})
                        if is_mvp:
                            builder.add(" (")
                            if mvp_emoji_id:
                                builder.add_premium("👑", mvp_emoji_id)
                            else:
                                builder.add("👑")
                            builder.add(" MVP)")
    return builder.build()


def build_transfermarkt_text(bundle: ResultBundle, facts: MatchFacts) -> str:
    """Текст для трансфермаркета (администратор копирует вручную, не публикуется)."""
    result = bundle.result
    if result.kind == KIND_CANCELLED:
        raise PostBuildError("Матч отменён — текст для трансфермаркета не формируется.")
    if result.home_score is None or result.away_score is None:
        raise PostBuildError("У результата нет счёта — текст не сформировать.")
    home_name = facts.home_full_name or facts.home_label or "Хозяева"
    away_name = facts.away_full_name or facts.away_label or "Гости"
    lines = [f"Счет: {result.home_score}:{result.away_score}"]
    for side, name in (("home", home_name), ("away", away_name)):
        lines.append(f"{name}:")
        for player in bundle.players_for(side):
            position = player.position.strip() or "—"
            lines.append(
                f"{player.nickname} | {position} | {player.goals}+{player.assists}+{player.saves}"
            )
    return "\n".join(lines)


def build_awards_post(
    title: str, selected: Mapping[str, RatedAppearance], *, rating_emojis: Mapping[int, str],
    emoji_fallbacks: Mapping[str, str], mvp_emoji_id: str | None = None, include_stats: bool = False,
) -> FormattedMessage:
    if not selected:
        raise PostBuildError("В туре пока нет подтверждённых оценок.")
    builder = _Builder(emoji_fallbacks)

    def add_player(player: RatedAppearance) -> None:
        if builder.add_emblem(premium_emoji_id=player.emoji_id, flag=player.flag):
            builder.add(" ")
        builder.add(f"{player.nickname} | ")
        if include_stats:
            builder.add(f"{player.goals}+{player.assists}+{player.saves} | ")
        _add_rating(builder, player.rating, rating_emojis)

    with builder.span("bold"):
        builder.add(f"Награды тура · {title}")
    mvp = selected.get("mvp")
    if mvp is not None:
        builder.add("\n\n")
        with builder.span("bold"):
            if mvp_emoji_id:
                builder.add_premium("👑", mvp_emoji_id)
                builder.add(" ")
            builder.add("Лучший игрок тура")
        builder.add("\n")
        add_player(mvp)
    builder.add("\n\n")
    with builder.span("bold"):
        builder.add("Символическая сборная")
    for slot, label in AWARD_SLOTS.items():
        if slot == "mvp":
            continue
        builder.add(f"\n{label} · ")
        if player := selected.get(slot):
            add_player(player)
        else:
            builder.add("—")
    return builder.build()


def standings_title(round_number: int | None, *, provisional: bool = False) -> str:
    if round_number is not None and round_number > 0:
        if provisional:
            return f"Промежуточная турнирная таблица лиги · {round_number}-й тур:"
        return f"Турнирная таблица лиги после {round_number}-го тура:"
    return "Турнирная таблица лиги:"


def build_standings_post(
    rows: Sequence[StandingRow],
    settings: SeasonSettings,
    *,
    round_number: int | None = None,
    emoji_fallbacks: Mapping[str, str] | None = None,
    league_emoji_id: str | None = None,
    zone_emoji_ids: Mapping[str, str] | None = None,
    provisional: bool = False,
) -> FormattedMessage:
    """Пост турнирной таблицы с цветовыми зонами и Premium-эмблемами."""
    if not rows:
        raise PostBuildError("В таблице нет участников — пост сформировать нельзя.")
    builder = _Builder(emoji_fallbacks)
    zones = standings_zones(settings)

    def add_zone(color: str) -> None:
        char = ZONE_EMOJI[color]
        if emoji_id := (zone_emoji_ids or {}).get(color):
            builder.add_premium(char, emoji_id)
        else:
            builder.add(char)

    with builder.span("bold"):
        if league_emoji_id:
            builder.add_premium("🌟", league_emoji_id)
        else:
            builder.add("🌟")
        builder.add(" " + standings_title(round_number, provisional=provisional))
    builder.add("\n")
    for row in rows:
        zone = next((item for item in zones if row.position <= item.through_position), zones[-1])
        builder.add("\n")
        add_zone(zone.color)
        builder.add(f" {row.position}. «")
        builder.add_emblem(
            premium_emoji_id=row.premium_emoji_id,
            flag=row.flag,
            fallback=FALLBACK_EMBLEM,
        )
        diff = format_goal_diff(row.goal_diff).replace("-", "−")
        builder.add(f"» | {row.label} — {row.points} очк. | {diff}")
    builder.add("\n")
    for zone in zones:
        builder.add("\n")
        add_zone(zone.color)
        builder.add(f" — {zone.label}")
    return builder.build()


__all__ = [
    "FALLBACK_EMBLEM",
    "PostBuildError",
    "ZONE_EMOJI",
    "build_channel_post",
    "build_standings_post",
    "build_transfermarkt_text",
    "round_caption",
    "standings_title",
]
