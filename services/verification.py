"""Сверка ожидаемого сообщения с тем, что фактически вернул Telegram."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from services.entities import CUSTOM_EMOJI, Entity, FormattedMessage, describe_entity


def _multiset_diff[T](expected: Sequence[T], actual: Sequence[T]) -> tuple[tuple[T, ...], tuple[T, ...]]:
    """Возвращает (отсутствующие, лишние) элементы с учётом кратности."""
    actual_left = Counter(actual)
    missing: list[T] = []
    for item in expected:
        if actual_left[item] > 0:
            actual_left[item] -= 1
        else:
            missing.append(item)
    expected_left = Counter(expected)
    extra: list[T] = []
    for item in actual:
        if expected_left[item] > 0:
            expected_left[item] -= 1
        else:
            extra.append(item)
    return tuple(missing), tuple(extra)


@dataclass(frozen=True, slots=True)
class VerificationResult:
    """Результат проверки фактически опубликованного сообщения."""

    text_ok: bool
    custom_emoji_ok: bool
    formatting_ok: bool
    expected_custom_emoji_ids: tuple[str, ...]
    actual_custom_emoji_ids: tuple[str, ...]
    missing_custom_emoji_ids: tuple[str, ...]
    extra_custom_emoji_ids: tuple[str, ...]
    expected_formatting: tuple[Entity, ...]
    actual_formatting: tuple[Entity, ...]
    missing_formatting: tuple[Entity, ...]
    extra_formatting: tuple[Entity, ...]

    @property
    def ok(self) -> bool:
        return self.text_ok and self.custom_emoji_ok and self.formatting_ok

    @property
    def details(self) -> str:
        """Понятное описание результата проверки на русском языке."""
        if self.ok:
            return (
                "Проверка пройдена: текст, Premium-эмодзи и форматирование сохранены."
            )
        lines: list[str] = ["Проверка не пройдена."]
        if not self.text_ok:
            lines.append("• Текст опубликованного сообщения отличается от исходного.")
        if not self.custom_emoji_ok:
            self._append_custom_emoji_details(lines)
        if not self.formatting_ok:
            self._append_formatting_details(lines)
        return "\n".join(lines)

    def _append_custom_emoji_details(self, lines: list[str]) -> None:
        expected = self.expected_custom_emoji_ids
        actual = self.actual_custom_emoji_ids
        if expected and not actual:
            lines.append(
                "• Premium-эмодзи не сохранились: Telegram вернул сообщение без единой "
                "сущности custom_emoji (эмодзи заменены обычными или удалены)."
            )
        elif expected == actual:
            lines.append("• Изменились UTF-16 границы Premium-эмодзи.")
        else:
            lines.append(
                f"• Premium-эмодзи сохранены не полностью: ожидалось {len(expected)}, "
                f"получено {len(actual)}."
            )
        if self.missing_custom_emoji_ids:
            lines.append(
                "  Не найдены ID: " + ", ".join(self.missing_custom_emoji_ids) + "."
            )
        if self.extra_custom_emoji_ids:
            lines.append(
                "  Лишние ID: " + ", ".join(self.extra_custom_emoji_ids) + "."
            )
        if (
            expected
            and actual
            and not self.missing_custom_emoji_ids
            and not self.extra_custom_emoji_ids
            and expected != actual
        ):
            lines.append("  Набор эмодзи совпал, но изменился их порядок.")

    def _append_formatting_details(self, lines: list[str]) -> None:
        lines.append(
            "• Форматирование сохранено не полностью: "
            f"ожидалось {len(self.expected_formatting)} сущностей, "
            f"получено {len(self.actual_formatting)}."
        )
        if self.missing_formatting:
            lines.append(
                "  Не найдены: "
                + "; ".join(describe_entity(entity) for entity in self.missing_formatting)
                + "."
            )
        if self.extra_formatting:
            lines.append(
                "  Лишние: "
                + "; ".join(describe_entity(entity) for entity in self.extra_formatting)
                + "."
            )


def normalize_actual_entities(actual_entities: Sequence[Entity]) -> tuple[Entity, ...]:
    """Сортирует фактические сущности в том же порядке, что и FormattedMessage."""
    return tuple(sorted(actual_entities, key=lambda item: (item.offset, item.length, item.type)))


def verify_message(
    expected: FormattedMessage,
    actual_text: str | None,
    actual_entities: Sequence[Entity],
) -> VerificationResult:
    """Сверяет текст, custom_emoji и форматирование с фактическим сообщением Telegram."""
    actual = normalize_actual_entities(actual_entities)
    text_ok = actual_text == expected.text

    expected_ids = expected.custom_emoji_ids
    actual_custom_emoji = tuple(entity for entity in actual if entity.type == CUSTOM_EMOJI)
    actual_ids = tuple(entity.custom_emoji_id for entity in actual_custom_emoji if entity.custom_emoji_id is not None)
    missing_ids, extra_ids = _multiset_diff(expected_ids, actual_ids)

    expected_formatting = expected.formatting_entities
    actual_formatting = tuple(entity for entity in actual if entity.type != CUSTOM_EMOJI)
    missing_formatting, extra_formatting = _multiset_diff(
        [entity.format_key() for entity in expected_formatting],
        [entity.format_key() for entity in actual_formatting],
    )
    # Восстанавливаем Entity для отчёта (с учётом кратности).
    def resolve(keys: Sequence[tuple[str, int, int, str, str]], source: Sequence[Entity]) -> tuple[Entity, ...]:
        used: set[int] = set()
        resolved: list[Entity] = []
        for key in keys:
            for index, candidate in enumerate(source):
                if index not in used and candidate.format_key() == key:
                    used.add(index)
                    resolved.append(candidate)
                    break
        return tuple(resolved)

    missing_entities = resolve(missing_formatting, expected_formatting)
    extra_entities = resolve(extra_formatting, actual_formatting)

    formatting_ok = not missing_formatting and not extra_formatting
    return VerificationResult(
        text_ok=text_ok,
        custom_emoji_ok=expected.custom_emoji_entities == actual_custom_emoji,
        formatting_ok=formatting_ok,
        expected_custom_emoji_ids=expected_ids,
        actual_custom_emoji_ids=actual_ids,
        missing_custom_emoji_ids=missing_ids,
        extra_custom_emoji_ids=extra_ids,
        expected_formatting=expected_formatting,
        actual_formatting=actual_formatting,
        missing_formatting=missing_entities,
        extra_formatting=extra_entities,
    )
