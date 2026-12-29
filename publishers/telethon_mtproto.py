"""Публикация через авторизованный аккаунт Telegram (Telethon / MTProto).

Telethon импортируется лениво: если способ не используется, модуль не тратит
память на загрузку библиотеки. Пароль, номер телефона и коды авторизации
здесь не запрашиваются и не сохраняются — только готовая сессия.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from config.logging import redact_secrets
from config.settings import Settings
from publishers.base import METHOD_TELETHON, PublicationOutcome, TelethonStatus
from publishers.session_security import secure_session_file, session_permissions_ok
from services.entities import Entity, EntityValidationError, FormattedMessage
from services.publication_media import CAPTION_LIMIT, Banner
from services.verification import verify_message

logger = logging.getLogger(__name__)

OPERATION_TIMEOUT_SECONDS = 45.0
STATUS_TIMEOUT_SECONDS = 20.0


class _ReadablePublishError(Exception):
    """Ошибка с готовым текстом для администратора."""


def to_telethon_entities(entities: Iterable[Entity]) -> list[Any]:
    """Строит TL-сущности Telethon из канонической модели."""
    from telethon.tl import types as tl

    result: list[Any] = []
    for entity in entities:
        if entity.type == "custom_emoji":
            result.append(
                tl.MessageEntityCustomEmoji(
                    offset=entity.offset,
                    length=entity.length,
                    document_id=int(entity.custom_emoji_id or "0"),
                )
            )
        elif entity.type == "bold":
            result.append(tl.MessageEntityBold(entity.offset, entity.length))
        elif entity.type == "italic":
            result.append(tl.MessageEntityItalic(entity.offset, entity.length))
        elif entity.type == "underline":
            result.append(tl.MessageEntityUnderline(entity.offset, entity.length))
        elif entity.type == "strikethrough":
            result.append(tl.MessageEntityStrike(entity.offset, entity.length))
        elif entity.type == "spoiler":
            result.append(tl.MessageEntitySpoiler(entity.offset, entity.length))
        elif entity.type == "blockquote":
            result.append(tl.MessageEntityBlockquote(entity.offset, entity.length, collapsed=False))
        elif entity.type == "expandable_blockquote":
            result.append(tl.MessageEntityBlockquote(entity.offset, entity.length, collapsed=True))
        elif entity.type == "code":
            result.append(tl.MessageEntityCode(entity.offset, entity.length))
        elif entity.type == "pre":
            result.append(
                tl.MessageEntityPre(entity.offset, entity.length, language=entity.language or "")
            )
        elif entity.type == "text_link":
            result.append(
                tl.MessageEntityTextUrl(entity.offset, entity.length, url=entity.url or "")
            )
    return result


def telethon_entity_to_entity(raw: Any) -> Entity | None:
    """Конвертирует TL-сущность Telethon в каноническую Entity."""
    from telethon.tl import types as tl

    try:
        if isinstance(raw, tl.MessageEntityCustomEmoji):
            if not raw.document_id:
                return None
            return Entity(
                type="custom_emoji",
                offset=raw.offset,
                length=raw.length,
                custom_emoji_id=str(raw.document_id),
            )
        if isinstance(raw, tl.MessageEntityBold):
            return Entity("bold", raw.offset, raw.length)
        if isinstance(raw, tl.MessageEntityItalic):
            return Entity("italic", raw.offset, raw.length)
        if isinstance(raw, tl.MessageEntityUnderline):
            return Entity("underline", raw.offset, raw.length)
        if isinstance(raw, tl.MessageEntityStrike):
            return Entity("strikethrough", raw.offset, raw.length)
        if isinstance(raw, tl.MessageEntitySpoiler):
            return Entity("spoiler", raw.offset, raw.length)
        if isinstance(raw, tl.MessageEntityCode):
            return Entity("code", raw.offset, raw.length)
        if isinstance(raw, tl.MessageEntityPre):
            return Entity("pre", raw.offset, raw.length, language=raw.language or "")
        if isinstance(raw, tl.MessageEntityTextUrl):
            return Entity("text_link", raw.offset, raw.length, url=raw.url)
        if isinstance(raw, tl.MessageEntityBlockquote):
            entity_type = "expandable_blockquote" if raw.collapsed else "blockquote"
            return Entity(entity_type, raw.offset, raw.length)
    except EntityValidationError:
        return None
    return None


def canonical_from_telethon(raw_entities: Iterable[Any] | None) -> tuple[Entity, ...]:
    result: list[Entity] = []
    for raw in raw_entities or ():
        converted = telethon_entity_to_entity(raw)
        if converted is not None:
            result.append(converted)
    return tuple(result)


def explain_telethon_error(exc: Exception, secrets: Iterable[str] = ()) -> str:
    """Понятное описание ошибки Telethon без секретов и путей сессии."""
    name = type(exc).__name__
    text = redact_secrets(str(exc), secrets)
    try:
        from telethon import errors
    except Exception:  # noqa: BLE001 - библиотека уже загружена при реальной ошибке
        errors = None  # type: ignore[assignment]

    if errors is not None:
        if isinstance(exc, errors.FloodWaitError):
            return (
                f"Telegram ограничил частоту запросов: нужно подождать {exc.seconds} с. "
                "Автоматический повтор не выполняется."
            )
        if isinstance(exc, errors.SlowModeWaitError):
            return (
                f"В канале включён медленный режим: следующая публикация возможна через "
                f"{exc.seconds} с. Автоматический повтор не выполняется."
            )
        if isinstance(exc, errors.ChatWriteForbiddenError):
            return (
                "Аккаунт Telethon не имеет прав на публикацию в тестовом канале. "
                "Назначьте аккаунт администратором канала с правом публикации."
            )
        if isinstance(exc, errors.ChatAdminRequiredError):
            return "Для публикации в тестовом канале аккаунту Telethon нужны права администратора."
        if isinstance(exc, errors.ChannelPrivateError):
            return "Тестовый канал приватный, или аккаунт Telethon не состоит в нём."
        if isinstance(exc, (errors.UsernameNotOccupiedError, errors.UsernameInvalidError)):
            return "Канал с указанным @username не найден. Проверьте TEST_CHANNEL_ID."
        if isinstance(exc, (errors.ChannelInvalidError, errors.PeerIdInvalidError)):
            return (
                "Не удалось найти тестовый канал по ID. Убедитесь, что аккаунт Telethon "
                "состоит в канале (является его администратором), и повторите попытку."
            )
        if isinstance(
            exc,
            (
                errors.UnauthorizedError,
                errors.AuthKeyError,
                errors.AuthKeyUnregisteredError,
                errors.SessionRevokedError,
                errors.UserDeactivatedError,
                errors.UserDeactivatedBanError,
            ),
        ):
            return (
                "Сессия Telethon недействительна или аккаунт недоступен. "
                "Повторите авторизацию: python -m scripts.authorize_telethon"
            )
        if isinstance(exc, errors.RPCError):
            message = getattr(exc, "message", None) or text
            return f"Telegram (MTProto) отклонил запрос: {name}: {message}."
    if isinstance(exc, TimeoutError):
        return "Превышено время ожидания ответа Telegram (Telethon)."
    if isinstance(exc, (ConnectionError, OSError)):
        return "Сетевая ошибка при подключении к Telegram через Telethon."
    if isinstance(exc, ValueError):
        return (
            "Не удалось определить тестовый канал или сущность сообщения. "
            "Убедитесь, что аккаунт Telethon состоит в тестовом канале, и повторите попытку."
        )
    return redact_secrets(f"Непредвиденная ошибка Telethon: {name}: {text}", secrets)


class TelethonPublisher:
    """Публикует сообщение от Premium-аккаунта и перечитывает его для проверки."""

    method = METHOD_TELETHON

    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._settings = settings
        self._secrets = settings.secret_values()
        self._client_factory = client_factory
        self._publication_lock = asyncio.Lock()
        self.api_id = settings.api_id
        self.api_hash = settings.api_hash
        self.session_path: Path = settings.session_path

    @property
    def configured(self) -> bool:
        return self.api_id is not None and bool(self.api_hash)

    def _new_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        from telethon import TelegramClient

        return TelegramClient(
            str(self.session_path),
            self.api_id,
            self.api_hash,
            connection_retries=2,
            request_retries=2,
            flood_sleep_threshold=0,
            timeout=15,
        )

    @asynccontextmanager
    async def _connected_client(self) -> AsyncIterator[Any]:
        client = self._new_client()
        try:
            await client.connect()
            yield client
        finally:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001 - отключение не должно скрывать исходную ошибку
                logger.debug("Не удалось корректно отключить Telethon-клиент")

    def _precheck(self) -> str | None:
        if not self.configured:
            return (
                "Telethon не настроен: задайте API_ID и API_HASH в .env и выполните "
                "python -m scripts.authorize_telethon."
            )
        if not self.session_path.is_file():
            return (
                "Файл сессии Telethon не найден. Выполните в терминале: "
                "python -m scripts.authorize_telethon."
            )
        secure_session_file(self.session_path)
        if not session_permissions_ok(self.session_path):
            return (
                "Права файла сессии Telethon слишком широкие. На Linux выполните: "
                "chmod 700 data && chmod 600 data/premium_account.session."
            )
        return None

    async def publish(
        self,
        channel_id: int | str,
        message: FormattedMessage,
        *,
        not_after: datetime | None = None,
        banner: Banner | None = None,
    ) -> PublicationOutcome:
        channel_label = str(channel_id)
        started = False

        def mark_started() -> None:
            nonlocal started
            if not_after is not None and datetime.now(UTC) >= not_after:
                raise _ReadablePublishError("Начало матча уже прошло. Отпись отменена.")
            started = True

        precheck_error = self._precheck()
        if precheck_error:
            return PublicationOutcome(
                method=self.method,
                sent=False,
                channel_id=channel_label,
                error=precheck_error,
            )
        try:
            async with self._publication_lock, asyncio.timeout(OPERATION_TIMEOUT_SECONDS), self._connected_client() as client:
                return await self._publish_with_client(client, channel_id, message, mark_started, banner)
        except _ReadablePublishError as exc:
            return PublicationOutcome(
                method=self.method,
                sent=False,
                channel_id=channel_label,
                error=str(exc),
            )
        except TimeoutError:
            return PublicationOutcome(
                method=self.method,
                sent=False,
                channel_id=channel_label,
                error=(
                    "Превышено время ожидания ответа Telegram через Telethon "
                    f"({OPERATION_TIMEOUT_SECONDS:.0f} с)."
                ),
                retry_after=None if started else 30,
                delivery_unknown=started,
            )
        except Exception as exc:  # noqa: BLE001 - ошибка возвращается администратору
            from telethon import errors

            logger.warning("Ошибка публикации Telethon: %s", type(exc).__name__)
            flood = isinstance(exc, errors.FloodWaitError)
            rejected = isinstance(exc, (errors.BadRequestError, errors.ForbiddenError, errors.UnauthorizedError))
            return PublicationOutcome(
                method=self.method,
                sent=False,
                channel_id=channel_label,
                error=explain_telethon_error(exc, self._secrets),
                retry_after=max(1, int(exc.seconds)) if flood else 30 if not started and isinstance(exc, OSError) else None,
                delivery_unknown=started and not (flood or rejected),
            )

    async def mark_checkin_stale(self, channel_id: int | str, message_id: int, message: FormattedMessage) -> None:
        from telethon import errors

        if error := self._precheck():
            raise RuntimeError(error)
        try:
            async with self._publication_lock, asyncio.timeout(OPERATION_TIMEOUT_SECONDS), self._connected_client() as client:
                entity = await self._resolve_channel(client, channel_id)
                await client.edit_message(
                    entity, message_id, message.text, formatting_entities=to_telethon_entities(message.entities),
                    parse_mode=None, link_preview=False,
                )
        except errors.MessageNotModifiedError:
            pass

    async def _resolve_channel(self, client: Any, channel_id: int | str) -> Any:
        try:
            return await client.get_input_entity(channel_id)
        except ValueError:
            # Для числового ID нужен access_hash: подгружаем диалоги аккаунта.
            await client.get_dialogs(limit=None)
            try:
                return await client.get_input_entity(channel_id)
            except ValueError as exc:
                raise _ReadablePublishError(
                    f"Не удалось найти тестовый канал {channel_id} в аккаунте Telethon. "
                    "Убедитесь, что аккаунт состоит в канале (или является его администратором)."
                ) from exc

    async def _publish_with_client(
        self,
        client: Any,
        channel_id: int | str,
        message: FormattedMessage,
        mark_started: Callable[[], None],
        banner: Banner | None = None,
    ) -> PublicationOutcome:
        channel_label = str(channel_id)
        if not await client.is_user_authorized():
            raise _ReadablePublishError(
                "Сессия Telethon не авторизована или недействительна. Выполните: "
                "python -m scripts.authorize_telethon."
            )

        me = await client.get_me()
        if me is None:
            raise _ReadablePublishError("Не удалось получить данные аккаунта Telethon.")
        if not getattr(me, "premium", False):
            raise _ReadablePublishError(
                "У аккаунта Telethon нет активной подписки Telegram Premium. "
                "Отправка Premium-эмодзи (custom emoji) с такого аккаунта невозможна, "
                "поэтому публикация не выполнялась."
            )

        entity = await self._resolve_channel(client, channel_id)
        raw_entities = to_telethon_entities(message.entities)
        if banner:
            from telethon.tl.types import InputMediaUploadedPhoto

            if len(message.text.encode("utf-16-le")) // 2 > CAPTION_LIMIT:
                raise _ReadablePublishError("Подпись превышает лимит Telegram. Разбейте публикацию.")
            uploaded = await client.upload_file(banner.content, file_name=banner.name)
            mark_started()
            sent = await client.send_file(
                entity, InputMediaUploadedPhoto(uploaded), caption=message.text,
                formatting_entities=raw_entities, parse_mode=None,
            )
        else:
            mark_started()
            sent = await client.send_message(
                entity, message.text, formatting_entities=raw_entities, link_preview=False, parse_mode=None,
            )
        sent_id = getattr(sent, "id", None)
        if sent_id is None:
            return PublicationOutcome(
                method=self.method,
                sent=True,
                channel_id=channel_label,
                error=(
                    "Telegram принял запрос, но не вернул ID сообщения — "
                    "проверить сохранение Premium-эмодзи невозможно."
                ),
            )

        try:
            actual = await client.get_messages(entity, ids=sent_id)
        except Exception as exc:  # noqa: BLE001 - сообщение уже могло быть отправлено
            logger.warning("Не удалось перечитать сообщение Telethon: %s", type(exc).__name__)
            return PublicationOutcome(
                method=self.method,
                sent=True,
                channel_id=channel_label,
                message_id=int(sent_id),
                verification=verify_message(message, None, ()),
                error=(
                    "Сообщение отправлено, но перечитать его для проверки не удалось: "
                    + explain_telethon_error(exc, self._secrets)
                ),
            )
        if isinstance(actual, list):
            actual = actual[0] if actual else None
        if actual is None:
            verification = verify_message(message, None, ())
            return PublicationOutcome(
                method=self.method,
                sent=True,
                channel_id=channel_label,
                message_id=int(sent_id),
                verification=verification,
                error="Сообщение отправлено, но перечитать его из канала для проверки не удалось.",
            )

        actual_text = getattr(actual, "message", None)
        raw_actual_entities = getattr(actual, "entities", None)
        actual_entities = canonical_from_telethon(raw_actual_entities)
        verification = verify_message(message, actual_text, actual_entities)
        return PublicationOutcome(
            method=self.method,
            sent=True,
            channel_id=channel_label,
            message_id=int(sent_id),
            verification=verification,
        )

    async def verify_channel_access(self, channel_id: int, group_id: int) -> None:
        """Check rights without posting a probe message."""
        from telethon import utils
        from telethon.tl.functions.channels import GetParticipantRequest
        from telethon.tl.types import (
            ChannelParticipantAdmin,
            ChannelParticipantCreator,
            ChannelParticipantLeft,
        )

        if error := self._precheck():
            raise ValueError(error)
        async with self._publication_lock, asyncio.timeout(OPERATION_TIMEOUT_SECONDS), self._connected_client() as client:
            me = await client.get_me() if await client.is_user_authorized() else None
            if me is None or not getattr(me, "premium", False):
                raise ValueError("Нужна авторизованная сессия Telethon с Premium.")
            channel = await self._resolve_channel(client, channel_id)
            group = await self._resolve_channel(client, group_id)
            if utils.get_peer_id(channel) != channel_id or utils.get_peer_id(group) != group_id:
                raise ValueError("Telethon не подтвердил идентификаторы канала и группы.")
            own = (await client(GetParticipantRequest(channel, "me"))).participant
            if not isinstance(own, ChannelParticipantCreator) and (
                not isinstance(own, ChannelParticipantAdmin) or not own.admin_rights.post_messages
            ):
                raise ValueError("Premium-аккаунту нужно право публиковать сообщения в основном канале.")
            membership = (await client(GetParticipantRequest(group, "me"))).participant
            if isinstance(membership, ChannelParticipantLeft) or getattr(membership, "left", False):
                raise ValueError("Premium-аккаунт должен состоять в группе обсуждений.")

    async def get_status(self) -> TelethonStatus:
        """Проверяет наличие сессии, авторизацию и наличие Premium."""
        if not self.configured:
            return TelethonStatus(
                configured=False,
                session_exists=self.session_path.is_file(),
            )
        if not self.session_path.is_file():
            return TelethonStatus(configured=True, session_exists=False)

        secure_session_file(self.session_path)
        if not session_permissions_ok(self.session_path):
            return TelethonStatus(
                configured=True,
                session_exists=True,
                error=(
                    "права файла сессии не ограничены (нужен режим 0600; на Linux: "
                    "chmod 600 data/premium_account.session)"
                ),
            )

        try:
            async with asyncio.timeout(STATUS_TIMEOUT_SECONDS):
                async with self._connected_client() as client:
                    authorized = bool(await client.is_user_authorized())
                    if not authorized:
                        return TelethonStatus(
                            configured=True,
                            session_exists=True,
                            authorized=False,
                        )
                    me = await client.get_me()
                    return TelethonStatus(
                        configured=True,
                        session_exists=True,
                        authorized=True,
                        premium=bool(getattr(me, "premium", False)),
                        username=getattr(me, "username", None),
                        user_id=getattr(me, "id", None),
                    )
        except TimeoutError:
            return TelethonStatus(
                configured=True,
                session_exists=True,
                error=f"Telegram не ответил за {STATUS_TIMEOUT_SECONDS:.0f} с.",
            )
        except Exception as exc:  # noqa: BLE001 - статус не должен ронять бота
            logger.warning("Не удалось проверить статус Telethon: %s", type(exc).__name__)
            return TelethonStatus(
                configured=True,
                session_exists=True,
                error=explain_telethon_error(exc, self._secrets),
            )
