"""Локальная первоначальная авторизация Telethon (MTProto).

Запуск только в терминале на компьютере администратора:
    python -m scripts.authorize_telethon

Скрипт сам запрашивает номер телефона, код из Telegram и (при необходимости)
пароль двухэтапной аутентификации. Эти данные не передаются боту, не пишутся
в логи и не сохраняются в файлы. Telethon сохраняет только ключ авторизации
в локальном файле сессии data/premium_account.session.
"""

from __future__ import annotations

import asyncio
import getpass
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.logging import redact_secrets  # noqa: E402
from config.settings import (  # noqa: E402
    ConfigError,
    TelethonCredentials,
    load_telethon_credentials,
)
from publishers.session_security import (  # noqa: E402
    secure_session_file,
    session_permissions_ok,
)


def _describe_user(me: object) -> str:
    username = getattr(me, "username", None)
    user_id = getattr(me, "id", None)
    premium = bool(getattr(me, "premium", False))
    name = f"@{username}" if username else "без username"
    return f"{name} (ID {user_id}), Telegram Premium: {'да' if premium else 'нет'}"


async def authorize(credentials: TelethonCredentials) -> int:
    from telethon import TelegramClient
    from telethon.errors import (
        FloodWaitError,
        PasswordHashInvalidError,
        PhoneCodeExpiredError,
        PhoneCodeInvalidError,
        SessionPasswordNeededError,
    )

    credentials.data_dir.mkdir(parents=True, exist_ok=True)
    secure_session_file(credentials.session_path)

    client = TelegramClient(
        str(credentials.session_path),
        credentials.api_id,
        credentials.api_hash,
    )
    secrets = (credentials.api_hash,)
    try:
        print("Подключение к Telegram (MTProto)…")
        await client.connect()

        if await client.is_user_authorized():
            me = await client.get_me()
            print("Сессия уже авторизована:", _describe_user(me))
        else:
            phone = input(
                "Номер телефона в международном формате (например, +79991234567): "
            ).strip()
            if not phone:
                print("Номер телефона не введён. Авторизация отменена.")
                return 1
            sent = await client.send_code_request(phone)
            code = input("Код подтверждения из Telegram (сообщение от Telegram): ").strip()
            if not code:
                print("Код не введён. Авторизация отменена.")
                return 1
            try:
                await client.sign_in(
                    phone=phone,
                    code=code,
                    phone_code_hash=sent.phone_code_hash,
                )
            except SessionPasswordNeededError:
                password = getpass.getpass(
                    "Пароль двухэтапной аутентификации (ввод скрыт, не сохраняется): "
                )
                if not password:
                    print("Пароль не введён. Авторизация отменена.")
                    return 1
                try:
                    await client.sign_in(password=password)
                except PasswordHashInvalidError:
                    print(
                        "Неверный пароль двухэтапной аутентификации. "
                        "Запустите скрипт заново."
                    )
                    return 1
                finally:
                    password = ""  # не держим пароль в памяти дольше необходимого
            except (PhoneCodeInvalidError, PhoneCodeExpiredError):
                print("Неверный или просроченный код подтверждения. Запустите скрипт заново.")
                return 1

            me = await client.get_me()
            print("Авторизация успешна:", _describe_user(me))
            if not bool(getattr(me, "premium", False)):
                print(
                    "Внимание: у аккаунта нет активного Telegram Premium. "
                    "Публикация Premium-эмодзи через этот аккаунт будет недоступна."
                )

        print(f"Файл сессии: {credentials.session_path}")
        print(
            "Сессия сохранена. Пароль и коды авторизации не сохранялись. "
            "Не передавайте файл сессии третьим лицам и не добавляйте его в Git."
        )
        return 0
    except FloodWaitError as exc:
        print(
            f"Telegram просит подождать {exc.seconds} с перед следующей попыткой. "
            "Авторизация не завершена."
        )
        return 1
    except Exception as exc:  # noqa: BLE001 - сообщение пользователю без секретов
        detail = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
        print(f"Не удалось авторизоваться: {detail}")
        return 1
    finally:
        try:
            await client.disconnect()
        finally:
            secure_session_file(credentials.session_path)


def main() -> int:
    try:
        credentials = load_telethon_credentials()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}")
        return 2

    print("=== LT League Bot · локальная авторизация Telethon ===")
    print("Данные вводятся только здесь, в терминале. Через Telegram-бота они не запрашиваются.")
    exit_code = asyncio.run(authorize(credentials))
    if exit_code == 0 and credentials.session_path.exists():
        if session_permissions_ok(credentials.session_path):
            print("Права файла сессии ограничены (на POSIX: 0600).")
        else:
            print(
                "Внимание: не удалось ограничить права файла сессии. "
                "На Linux выполните: chmod 700 data && chmod 600 data/premium_account.session"
            )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
