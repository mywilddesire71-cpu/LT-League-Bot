"""Общие модели публикаторов."""

from __future__ import annotations

from dataclasses import dataclass

from services.verification import VerificationResult

METHOD_BOT_API = "bot_api"
METHOD_TELETHON = "telethon"

METHOD_LABELS: dict[str, str] = {
    METHOD_BOT_API: "Telegram Bot API",
    METHOD_TELETHON: "Telethon (Premium-аккаунт)",
}


@dataclass(frozen=True, slots=True)
class PublicationOutcome:
    """Результат одной попытки публикации."""

    method: str
    sent: bool
    channel_id: str
    message_id: int | None = None
    verification: VerificationResult | None = None
    error: str | None = None
    retry_after: int | None = None
    delivery_unknown: bool = False

    @property
    def verified(self) -> bool:
        return bool(self.sent and self.verification is not None and self.verification.ok)


@dataclass(frozen=True, slots=True)
class TelethonStatus:
    """Фактическое состояние Telethon-сессии, полученное при проверке."""

    configured: bool
    session_exists: bool
    authorized: bool | None = None
    premium: bool | None = None
    username: str | None = None
    user_id: int | None = None
    error: str | None = None

    @property
    def summary(self) -> str:
        if not self.configured:
            return "не настроен (API_ID и API_HASH не заданы)"
        if not self.session_exists:
            return "сессия не найдена — выполните scripts/authorize_telethon.py"
        if self.error:
            return f"ошибка проверки: {self.error}"
        if self.authorized is False:
            return "сессия не авторизована — выполните scripts/authorize_telethon.py"
        name = f" (@{self.username})" if self.username else ""
        premium = "да" if self.premium else "нет — отправка custom emoji недоступна"
        return f"авторизован{name}; Telegram Premium: {premium}"
