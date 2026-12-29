"""Механизмы публикации: Bot API и Telethon (MTProto)."""

from publishers.base import (
    METHOD_BOT_API,
    METHOD_LABELS,
    METHOD_TELETHON,
    PublicationOutcome,
    TelethonStatus,
)
from publishers.bot_api import BotApiPublisher, explain_bot_api_error, to_aiogram_entities
from publishers.session_security import secure_session_file, session_permissions_ok
from publishers.telethon_mtproto import (
    TelethonPublisher,
    canonical_from_telethon,
    explain_telethon_error,
    telethon_entity_to_entity,
    to_telethon_entities,
)

__all__ = [
    "METHOD_BOT_API",
    "METHOD_LABELS",
    "METHOD_TELETHON",
    "BotApiPublisher",
    "PublicationOutcome",
    "TelethonPublisher",
    "TelethonStatus",
    "canonical_from_telethon",
    "explain_bot_api_error",
    "explain_telethon_error",
    "secure_session_file",
    "session_permissions_ok",
    "telethon_entity_to_entity",
    "to_aiogram_entities",
    "to_telethon_entities",
]
