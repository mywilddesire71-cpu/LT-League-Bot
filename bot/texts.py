"""Тексты интерфейса и HTML-карточки отчётов (русский язык)."""

from __future__ import annotations

import html
from datetime import datetime
from zoneinfo import ZoneInfo

from database.repositories import TemplateRecord
from publishers.base import METHOD_BOT_API, METHOD_LABELS
from services.entities import CUSTOM_EMOJI, ENTITY_TYPE_LABELS, FormattedMessage
from services.publishing import PublishReport
from services.system_status import SystemStatus

DENIED_MESSAGE = "⛔ Доступ к панели администратора LT League Bot ограничен."
DENIED_CALLBACK = "⛔ Доступ запрещён."
STALE_SESSION_TEXT = (
    "Сессия устарела или уже использована. Откройте предпросмотр шаблона и начните заново."
)
WAITING_PROMPT_TEXT = (
    "💎 <b>Тест Premium-эмодзи</b>\n\n"
    "Отправьте боту одно текстовое сообщение с Premium-эмодзи и форматированием.\n"
    "Поддерживаются: обычные и Premium-эмодзи, жирный, курсив, подчёркивание, "
    "зачёркивание, спойлер, цитаты, моноширинный текст, блок кода, ссылки и переносы строк.\n\n"
    "Я извлеку сущности с учётом UTF-16, сохраню шаблон в SQLite и покажу предпросмотр. "
    "Публикация произойдёт только после отдельного подтверждения и только в выбранный канал."
)
MENU_TEXT = (
    "🏆 <b>LT League Bot</b>\n"
    "<i>Phase 03 — Schedule Engine</i>\n\n"
    "Панель администратора. Выберите раздел:"
)
CANCELLED_TEXT = "❌ Действие отменено. Ничего не опубликовано."
STATUS_LOADING_TEXT = "⏳ Проверяю состояние системы…"


def _esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _join_ids(ids: tuple[str, ...], limit: int = 300) -> str:
    return truncate(", ".join(ids), limit)


def local_time_text(created_at: datetime, timezone: str) -> str:
    return created_at.astimezone(ZoneInfo(timezone)).strftime("%d.%m.%Y %H:%M")


def format_template_list(templates: list[TemplateRecord], timezone: str) -> str:
    if not templates:
        return (
            "🎨 <b>Тест шаблона</b>\n\n"
            "Сохранённых шаблонов пока нет. Нажмите «💎 Тест Premium» в главном меню "
            "и отправьте сообщение с Premium-эмодзи — оно появится здесь."
        )
    lines = [
        "🎨 <b>Тест шаблона</b>",
        "",
        f"Сохранённые шаблоны (показаны последние {len(templates)}). "
        "Выберите шаблон для предпросмотра и публикации:",
        "",
    ]
    for template in templates:
        lines.append(
            f"• <b>#{template.id}</b> · {_esc(local_time_text(template.created_at, timezone))} · "
            f"Premium-эмодзи: {len(template.message.custom_emoji_ids)} · "
            f"всего сущностей: {len(template.message.entities)}"
        )
    return "\n".join(lines)


def _format_entity_line(message: FormattedMessage, entity_index: int) -> str:
    entity = message.entities[entity_index]
    label = ENTITY_TYPE_LABELS.get(entity.type, entity.type)
    position = f"[{entity.offset}:{entity.offset + entity.length}]"
    covered = truncate(message.entity_text(entity), 40)
    line = f"• <b>{_esc(label)}</b> <code>{position}</code> «{_esc(covered)}»"
    if entity.type == CUSTOM_EMOJI:
        line += f" · ID <code>{_esc(entity.custom_emoji_id)}</code>"
    elif entity.type == "text_link" and entity.url:
        line += f" · {_esc(truncate(entity.url, 80))}"
    elif entity.type == "pre" and entity.language:
        line += f" · {_esc(entity.language)}"
    return line


def format_preview_card(
    template: TemplateRecord,
    *,
    timezone: str,
    channel_id: str,
    native_warning: str | None = None,
    max_text: int = 600,
    max_entities: int = 15,
) -> str:
    message = template.message
    lines: list[str] = [
        f"💎 <b>Предпросмотр шаблона #{template.id}</b>",
        f"<i>{_esc(template.name)}</i> · {_esc(local_time_text(template.created_at, timezone))}",
        "",
        f"Premium-эмодзи: <b>{len(message.custom_emoji_ids)}</b> · "
        f"сущностей: <b>{len(message.entities)}</b> (смещения UTF-16)",
    ]
    if native_warning:
        lines.extend(["", f"⚠️ {_esc(truncate(native_warning, 400))}"])

    text_preview = truncate(message.text, max_text)
    lines.extend(["", "📝 <b>Текст:</b>", f"<pre>{_esc(text_preview)}</pre>"])
    if len(text_preview) < len(message.text):
        lines.append(
            f"<i>Показаны первые {max_text} символов; сохранён и будет опубликован весь текст.</i>"
        )

    lines.extend(["", "🧩 <b>Сущности (UTF-16):</b>"])
    if not message.entities:
        lines.append("— нет")
    else:
        shown = message.entities[:max_entities]
        for index in range(len(shown)):
            lines.append(_format_entity_line(message, index))
        if len(message.entities) > max_entities:
            lines.append(f"… и ещё {len(message.entities) - max_entities} сущностей")

    lines.extend(
        [
            "",
            f"Тестовый канал: <code>{_esc(channel_id)}</code>",
            "Выберите способ публикации. Сообщение будет отправлено только после подтверждения.",
        ]
    )
    return "\n".join(lines)


def format_confirmation(
    template: TemplateRecord,
    *,
    method: str,
    channel_id: str,
    timezone: str,
) -> str:
    message = template.message
    return "\n".join(
        [
            "⚠️ <b>Подтверждение публикации</b>",
            "",
            f"Шаблон: <b>#{template.id}</b> · {_esc(local_time_text(template.created_at, timezone))}",
            f"Способ: <b>{_esc(METHOD_LABELS.get(method, method))}</b>",
            f"Канал: <code>{_esc(channel_id)}</code>",
            f"Premium-эмодзи к отправке: <b>{len(message.custom_emoji_ids)}</b>",
            f"Сущностей форматирования: <b>{len(message.formatting_entities)}</b>",
            "",
            "Нажмите «✅ Опубликовать», чтобы отправить сообщение в выбранный канал. "
            "До подтверждения ничего не публикуется.",
        ]
    )


def format_publish_result(report: PublishReport) -> str:
    outcome = report.outcome
    template = report.template
    verification = outcome.verification
    method_label = METHOD_LABELS.get(outcome.method, outcome.method)
    if report.record_id is None:
        record_note = "⚠️ Не удалось записать попытку в SQLite (подробности в логах)."
    else:
        record_note = f"Попытка записана в SQLite (запись #{report.record_id})."

    lines: list[str] = [
        "📤 <b>Результат публикации</b>",
        "",
        f"Шаблон: <b>#{template.id}</b>",
        f"Способ: <b>{_esc(method_label)}</b>",
        f"Канал: <code>{_esc(outcome.channel_id)}</code>",
    ]
    if outcome.message_id is not None:
        lines.append(f"ID сообщения: <code>{outcome.message_id}</code>")
    lines.append("")

    if not outcome.sent:
        lines.append("❌ <b>Сообщение не опубликовано</b>")
        lines.append(_esc(truncate(outcome.error or "Telegram не принял сообщение; причина не указана.", 1500)))
        lines.append("")
        lines.append(record_note)
        return "\n".join(lines)

    lines.append("📨 Отправка: ✅ Telegram принял сообщение")
    if verification is None:
        lines.append("❌ <b>Проверка не выполнена</b>")
        lines.append(_esc(outcome.error or "Telegram не вернул данные для проверки."))
    else:
        lines.append("")
        if verification.ok:
            lines.append("✅ <b>Проверка пройдена</b>")
            lines.append("• Текст совпадает с исходным.")
            lines.append(
                f"• Premium-эмодзи сохранены: {len(verification.actual_custom_emoji_ids)} "
                f"из {len(verification.expected_custom_emoji_ids)}."
            )
            lines.append(
                f"• Форматирование сохранено: {len(verification.actual_formatting)} "
                f"из {len(verification.expected_formatting)} сущностей."
            )
            if verification.expected_custom_emoji_ids:
                lines.append(
                    "• ID: <code>"
                    + _esc(_join_ids(verification.expected_custom_emoji_ids))
                    + "</code>"
                )
        else:
            lines.append("❌ <b>Проверка не пройдена</b>")
            lines.append(
                ("✅" if verification.text_ok else "❌")
                + " Текст: "
                + ("совпадает." if verification.text_ok else "отличается от исходного.")
            )
            lines.append(
                ("✅" if verification.custom_emoji_ok else "❌")
                + f" Premium-эмодзи: ожидалось {len(verification.expected_custom_emoji_ids)}, "
                f"получено {len(verification.actual_custom_emoji_ids)}."
            )
            lines.append(
                ("✅" if verification.formatting_ok else "❌")
                + f" Форматирование: ожидалось {len(verification.expected_formatting)}, "
                f"получено {len(verification.actual_formatting)}."
            )
            if verification.expected_custom_emoji_ids:
                lines.append(
                    "Ожидались ID: <code>"
                    + _esc(_join_ids(verification.expected_custom_emoji_ids))
                    + "</code>"
                )
            if verification.actual_custom_emoji_ids:
                lines.append(
                    "Получены ID: <code>"
                    + _esc(_join_ids(verification.actual_custom_emoji_ids))
                    + "</code>"
                )
            else:
                lines.append("Получено custom_emoji-сущностей: <b>0</b>.")
            lines.append("")
            lines.append("<blockquote>" + _esc(truncate(verification.details, 1800)) + "</blockquote>")
            if outcome.error:
                lines.append(_esc(truncate(outcome.error, 800)))
            if outcome.method == METHOD_BOT_API and not verification.custom_emoji_ok:
                from publishers.bot_api import BOT_API_CUSTOM_EMOJI_NOTE

                lines.append("")
                lines.append("💡 " + _esc(BOT_API_CUSTOM_EMOJI_NOTE))

    lines.append("")
    lines.append(record_note)
    return "\n".join(lines)


def format_status(status: SystemStatus) -> str:
    lines: list[str] = [
        "⚙️ <b>Статус системы</b>",
        "<i>Phase 01 — Foundation &amp; Premium Publishing Test</i>",
        "",
        f"🕒 Время: <b>{_esc(status.local_time)}</b> ({_esc(status.timezone)})",
        "",
        "🤖 <b>Telegram Bot API</b>",
    ]
    if status.bot_error:
        lines.append(f"• Бот: ❌ {_esc(status.bot_error)}")
    else:
        username = f"@{status.bot_username}" if status.bot_username else "username не задан"
        lines.append(f"• Бот: ✅ {_esc(username)} (ID <code>{status.bot_id}</code>)")

    channel_label = f"<code>{_esc(status.channel_id)}</code>"
    if status.channel_title:
        channel_label += f" · {_esc(status.channel_title)}"
    lines.append(f"• Тестовый канал: {channel_label}")
    mark = "✅" if status.channel_ok else "❌"
    lines.append(f"• Доступ к каналу: {mark} {_esc(status.channel_note)}")
    lines.extend(
        [
            "",
            "💎 <b>Telethon (MTProto, Premium-аккаунт)</b>",
            f"• {_esc(status.telethon.summary)}",
            "",
            "🗄 <b>SQLite</b>",
            f"• Шаблонов: <b>{status.templates_count}</b>",
            f"• Попыток публикации: <b>{status.publications_total}</b>, "
            f"из них с успешной проверкой: <b>{status.publications_verified}</b>",
        ]
    )
    return "\n".join(lines)
