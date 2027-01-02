"""Сервис публикации: выбор способа, фактическая отправка и запись результата."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from aiogram import Bot

from config.logging import redact_secrets
from config.settings import Settings
from database.repositories import (
    PublicationRepository,
    TemplateRecord,
    TemplateRepository,
)
from publishers.base import (
    METHOD_BOT_API,
    METHOD_TELETHON,
    PublicationOutcome,
)
from publishers.bot_api import BotApiPublisher
from publishers.telethon_mtproto import TelethonPublisher
from services.channel_routing import ChannelRouting, ChannelRoutingError
from services.entities import FormattedMessage
from services.publication_media import Banner

logger = logging.getLogger(__name__)


class TemplateNotFoundError(LookupError):
    """Шаблон не найден в базе данных."""


class UnsupportedPublishMethodError(ValueError):
    """Неизвестный способ публикации."""


@dataclass(frozen=True, slots=True)
class PublishReport:
    outcome: PublicationOutcome
    template: TemplateRecord
    record_id: int | None


@dataclass(frozen=True, slots=True)
class FormattedPublishReport:
    """Отчёт публикации произвольного сообщения (например, расписания тура)."""

    outcome: PublicationOutcome
    message: FormattedMessage
    record_id: int | None


def formatted_delivery_key(key: str, message: FormattedMessage, banner: Banner | None = None) -> str:
    digest = sha256()
    digest.update(message.text.encode())
    digest.update(message.entities_json().encode())
    if banner:
        digest.update(banner.content)
    return f"{key}:{digest.hexdigest()}"


class PublishingService:
    """Publishes only to the explicitly selected destination and records delivery."""

    def __init__(
        self,
        *,
        settings: Settings,
        templates: TemplateRepository,
        publications: PublicationRepository,
        bot_publisher: BotApiPublisher,
        telethon_publisher: TelethonPublisher,
        routing: ChannelRouting | None = None,
    ) -> None:
        self._settings = settings
        self._templates = templates
        self._publications = publications
        self._bot_publisher = bot_publisher
        self._telethon_publisher = telethon_publisher
        self._routing = routing

    async def publish_template(
        self, template_id: int, method: str, bot: Bot, *, expected: str | None = None,
    ) -> PublishReport:
        if method not in (METHOD_BOT_API, METHOD_TELETHON):
            raise UnsupportedPublishMethodError(f"Неизвестный способ публикации: {method!r}.")
        template = await self._templates.get(template_id)
        if template is None:
            raise TemplateNotFoundError(f"Шаблон #{template_id} не найден.")
        if self._routing is not None:
            row = await self._routing.db.fetchone("SELECT channel_scope FROM templates WHERE id=?", (template.id,))
            if row is None or row["channel_scope"] != self._routing.current.scope:
                raise ChannelRoutingError("Шаблон создан для другого канала. Создайте новый предпросмотр в этом режиме.")
            if expected is None and self._routing.current.mode == "TEST":
                expected = self._routing.current.token
        outcome, record_id = await self._routed_message(
            template.message, method, template_id=template.id, bot=bot, expected=expected,
            delivery_key=f"template:{template.id}",
        )
        return PublishReport(outcome=outcome, template=template, record_id=record_id)

    async def publish_formatted(
        self, message: FormattedMessage, method: str, bot: Bot, *, not_after: datetime | None = None,
        banner: Banner | None = None,
        expected: str | None = None, season_id: int | None = None, delivery_key: str | None = None,
    ) -> FormattedPublishReport:
        """Publish a formatted post with the selected destination and retry policy."""
        if method not in (METHOD_BOT_API, METHOD_TELETHON):
            raise UnsupportedPublishMethodError(f"Неизвестный способ публикации: {method!r}.")
        if banner and method != METHOD_TELETHON:
            raise UnsupportedPublishMethodError("Баннеры публикуются через Telethon.")
        outcome, record_id = await self._routed_message(
            message, method, template_id=None, bot=bot, not_after=not_after, banner=banner,
            expected=expected, season_id=season_id, delivery_key=delivery_key,
        )
        return FormattedPublishReport(outcome=outcome, message=message, record_id=record_id)

    async def mark_checkin_stale(self, message_id: int, message: FormattedMessage) -> None:
        if self._routing is None:
            await self._telethon_publisher.mark_checkin_stale(self._settings.test_channel_id, message_id, message)
            return
        async with self._routing.lock:
            await self._telethon_publisher.mark_checkin_stale(self._routing.current.channel, message_id, message)

    async def _routed_message(
        self, message: FormattedMessage, method: str, *, expected: str | None,
        season_id: int | None = None, delivery_key: str | None = None, banner: Banner | None = None, **kwargs,
    ) -> tuple[PublicationOutcome, int | None]:
        routing = self._routing
        if routing is None:
            return await self._publish_message(message, method, banner=banner, **kwargs)
        async with routing.lock:
            selected = await routing.authorize(expected, season_id)
            channel = str(selected.channel)
            key = None
            if delivery_key:
                key = formatted_delivery_key(delivery_key, message, banner)
                async with routing.db.transaction() as tx:
                    exists = await tx.fetchone(
                        "SELECT state FROM publication_delivery WHERE channel_id=? AND delivery_key=?",
                        (channel, key),
                    )
                    if exists:
                        raise ChannelRoutingError("Эта публикация уже отправлена или её доставка требует проверки.")
                    await tx.execute("INSERT INTO publication_delivery VALUES (?,?,'sending',NULL)", (channel, key))
            outcome, record = await self._publish_message(
                message, method, destination=selected.channel, banner=banner, **kwargs,
            )
            if key:
                if outcome.sent or outcome.delivery_unknown:
                    await routing.db.execute(
                        "UPDATE publication_delivery SET state=?, message_id=? WHERE channel_id=? AND delivery_key=?",
                        ("sent" if outcome.sent else "uncertain", outcome.message_id, channel, key),
                    )
                else:
                    await routing.db.execute(
                        "DELETE FROM publication_delivery WHERE channel_id=? AND delivery_key=?", (channel, key),
                    )
            return outcome, record

    async def _publish_message(
        self,
        message: FormattedMessage,
        method: str,
        *,
        template_id: int | None,
        bot: Bot,
        not_after: datetime | None = None,
        banner: Banner | None = None,
        destination: int | str | None = None,
    ) -> tuple[PublicationOutcome, int | None]:
        # Канал берётся только из конфигурации, а не из данных callback/сообщения.
        channel_id = destination if destination is not None else self._settings.test_channel_id
        channel_label = str(channel_id)

        try:
            if method == METHOD_BOT_API:
                outcome = await self._bot_publisher.publish(bot, channel_id, message)
            else:
                kwargs = {}
                if not_after:
                    kwargs["not_after"] = not_after
                if banner:
                    kwargs["banner"] = banner
                outcome = await self._telethon_publisher.publish(channel_id, message, **kwargs)
        except Exception as exc:  # noqa: BLE001 - ошибка должна попасть в отчёт администратору
            logger.error("Сбой публикации (%s): %s", method, type(exc).__name__)
            detail = redact_secrets(
                f"{type(exc).__name__}: {exc}", self._settings.secret_values()
            )
            outcome = PublicationOutcome(
                method=method,
                sent=False,
                channel_id=channel_label,
                error=f"Внутренняя ошибка публикации: {detail}",
                delivery_unknown=True,
            )

        verification = outcome.verification
        try:
            record = await self._publications.save(
                template_id=template_id,
                method=method,
                channel_id=channel_label,
                sent=outcome.sent,
                verified=outcome.verified,
                message_id=outcome.message_id,
                expected_custom_emoji_ids=message.custom_emoji_ids,
                actual_custom_emoji_ids=(
                    verification.actual_custom_emoji_ids if verification is not None else ()
                ),
                expected_formatting_count=len(message.formatting_entities),
                actual_formatting_count=(
                    len(verification.actual_formatting) if verification is not None else 0
                ),
                error=outcome.error,
                details=verification.details if verification is not None else None,
            )
            record_id: int | None = record.id
        except Exception:  # noqa: BLE001 - сообщение уже могло быть опубликовано
            logger.exception("Не удалось сохранить попытку публикации в SQLite")
            record_id = None
        return outcome, record_id
