"""Тесты локального скрипта авторизации Telethon (без обращения к Telegram)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)

import scripts.authorize_telethon as script
from config.settings import ConfigError, TelethonCredentials
from tests.fakes import API_HASH

PHONE = "+79991234567"
LOGIN_CODE = "54321"
PASSWORD = "my-super-secret-2fa-password"
API_ID = 12345


class FakeAuthClient:
    instances: list[FakeAuthClient] = []
    code_error: Exception | None = None
    password_error: Exception | None = None

    def __init__(self, session_path: str, api_id: int, api_hash: str) -> None:
        self.session_path = session_path
        self.api_id = api_id
        self.api_hash = api_hash
        self.connected = False
        self.disconnected = False
        self.authorized = False
        self.premium = True
        self.sent_codes: list[str] = []
        self.sign_in_calls: list[dict[str, Any]] = []
        self.send_code_error: Exception | None = None
        self.code_error = type(self).code_error
        self.password_error = type(self).password_error
        FakeAuthClient.instances.append(self)

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnected = True

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def send_code_request(self, phone: str) -> Any:
        self.sent_codes.append(phone)
        if self.send_code_error is not None:
            raise self.send_code_error
        return SimpleNamespace(phone_code_hash="phone-code-hash")

    async def sign_in(
        self,
        *,
        phone: str | None = None,
        code: str | None = None,
        phone_code_hash: str | None = None,
        password: str | None = None,
    ) -> Any:
        self.sign_in_calls.append(
            {
                "phone": phone,
                "code": code,
                "phone_code_hash": phone_code_hash,
                "password": password,
            }
        )
        if password is None:
            if self.code_error is not None:
                raise self.code_error
            raise SessionPasswordNeededError(request=None)
        if self.password_error is not None:
            raise self.password_error
        self.authorized = True
        return SimpleNamespace(id=4242)

    async def get_me(self) -> Any:
        return SimpleNamespace(
            id=4242,
            username="lt_admin",
            premium=self.premium,
        )


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> type[FakeAuthClient]:
    FakeAuthClient.instances = []
    monkeypatch.setattr("telethon.TelegramClient", FakeAuthClient)
    return FakeAuthClient


def credentials(tmp_path: Path) -> TelethonCredentials:
    data_dir = tmp_path / "data"
    return TelethonCredentials(
        api_id=API_ID,
        api_hash=API_HASH,
        session_path=data_dir / "premium_account.session",
        data_dir=data_dir,
    )


def set_inputs(monkeypatch: pytest.MonkeyPatch, answers: list[str]) -> list[str]:
    prompts: list[str] = []

    def fake_input(prompt: str = "") -> str:
        prompts.append(prompt)
        return answers.pop(0)

    monkeypatch.setattr("builtins.input", fake_input)
    return prompts


def set_password(monkeypatch: pytest.MonkeyPatch, value: str) -> list[str]:
    prompts: list[str] = []

    def fake_getpass(prompt: str = "") -> str:
        prompts.append(prompt)
        return value

    monkeypatch.setattr(script.getpass, "getpass", fake_getpass)
    return prompts


async def test_authorize_full_flow_does_not_store_secrets(
    fake_client: type[FakeAuthClient],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prompts = set_inputs(monkeypatch, [PHONE, LOGIN_CODE])
    password_prompts = set_password(monkeypatch, PASSWORD)
    creds = credentials(tmp_path)

    exit_code = await script.authorize(creds)

    assert exit_code == 0
    assert len(fake_client.instances) == 1
    client = fake_client.instances[0]
    assert client.session_path == str(creds.session_path)
    assert client.api_id == API_ID
    assert client.api_hash == API_HASH
    assert client.connected is True
    assert client.disconnected is True
    assert client.sent_codes == [PHONE]
    assert client.sign_in_calls == [
        {"phone": PHONE, "code": LOGIN_CODE, "phone_code_hash": "phone-code-hash", "password": None},
        {"phone": None, "code": None, "phone_code_hash": None, "password": PASSWORD},
    ]
    assert client.authorized is True
    assert len(prompts) == 2
    assert "Номер телефона" in prompts[0]
    assert "Код подтверждения" in prompts[1]
    assert len(password_prompts) == 1
    assert "Пароль двухэтапной аутентификации" in password_prompts[0]

    # Скрипт создал каталог data (для сессии), но не сохранил пароль/код в файлы.
    assert creds.data_dir.is_dir()
    for path in tmp_path.rglob("*"):
        if path.is_file():
            content = path.read_bytes()
            assert PASSWORD.encode() not in content
            assert LOGIN_CODE.encode() not in content

    out = capsys.readouterr().out
    assert "Авторизация успешна" in out
    assert "@lt_admin" in out
    assert "Telegram Premium: да" in out
    assert "Пароль и коды авторизации не сохранялись" in out
    assert PASSWORD not in out
    assert LOGIN_CODE not in out
    assert API_HASH not in out


async def test_authorize_already_authorized_session_does_not_ask_inputs(
    fake_client: type[FakeAuthClient],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "builtins.input", lambda *a, **k: (_ for _ in ()).throw(AssertionError("input не нужен"))
    )
    monkeypatch.setattr(
        script.getpass,
        "getpass",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("пароль не нужен")),
    )

    # Предварительно авторизованная сессия.
    original_init = FakeAuthClient.__init__

    def authorized_init(self: FakeAuthClient, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        self.authorized = True
        self.premium = True

    monkeypatch.setattr(FakeAuthClient, "__init__", authorized_init)

    exit_code = await script.authorize(credentials(tmp_path))

    assert exit_code == 0
    client = fake_client.instances[0]
    assert client.sent_codes == []
    assert client.sign_in_calls == []
    assert client.disconnected is True
    out = capsys.readouterr().out
    assert "Сессия уже авторизована" in out
    assert "Telegram Premium: да" in out


async def test_authorize_warns_when_account_has_no_premium(
    fake_client: type[FakeAuthClient],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    set_inputs(monkeypatch, [PHONE, LOGIN_CODE])
    set_password(monkeypatch, PASSWORD)

    original_get_me = FakeAuthClient.get_me

    async def get_me_without_premium(self: FakeAuthClient) -> Any:
        me = await original_get_me(self)
        me.premium = False
        return me

    monkeypatch.setattr(FakeAuthClient, "get_me", get_me_without_premium)

    exit_code = await script.authorize(credentials(tmp_path))

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "Авторизация успешна" in out
    assert "Telegram Premium: нет" in out
    assert "нет активного Telegram Premium" in out


async def test_authorize_empty_phone_or_code_is_cancelled(
    fake_client: type[FakeAuthClient],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    set_inputs(monkeypatch, [""])
    creds = credentials(tmp_path)

    assert await script.authorize(creds) == 1
    assert "Номер телефона не введён" in capsys.readouterr().out
    assert fake_client.instances[0].sent_codes == []
    assert fake_client.instances[0].disconnected is True

    # Следующий запуск: телефон введён, код пустой.
    set_inputs(monkeypatch, [PHONE, ""])
    assert await script.authorize(creds) == 1
    assert "Код не введён" in capsys.readouterr().out
    assert fake_client.instances[1].sent_codes == [PHONE]
    assert fake_client.instances[1].sign_in_calls == []
    assert fake_client.instances[1].disconnected is True


async def test_authorize_flood_wait_reports_seconds(
    fake_client: type[FakeAuthClient],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    set_inputs(monkeypatch, [PHONE])

    original_init = FakeAuthClient.__init__

    def init_with_error(self: FakeAuthClient, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        self.send_code_error = FloodWaitError(request=None, capture=12)

    monkeypatch.setattr(FakeAuthClient, "__init__", init_with_error)

    exit_code = await script.authorize(credentials(tmp_path))

    assert exit_code == 1
    out = capsys.readouterr().out
    assert "12 с" in out
    assert "Авторизация не завершена" in out
    assert fake_client.instances[0].disconnected is True


async def test_authorize_error_redacts_api_hash(
    fake_client: type[FakeAuthClient],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    set_inputs(monkeypatch, [PHONE])

    original_init = FakeAuthClient.__init__

    def init_with_error(self: FakeAuthClient, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        self.send_code_error = RuntimeError(f"unexpected failure {API_HASH}")

    monkeypatch.setattr(FakeAuthClient, "__init__", init_with_error)

    exit_code = await script.authorize(credentials(tmp_path))

    assert exit_code == 1
    out = capsys.readouterr().out
    assert "Не удалось авторизоваться" in out
    assert API_HASH not in out
    assert "***" in out


@pytest.mark.parametrize(
    "error_cls", [PhoneCodeInvalidError, PhoneCodeExpiredError]
)
async def test_authorize_invalid_or_expired_code_is_reported(
    fake_client: type[FakeAuthClient],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    error_cls: type[Exception],
) -> None:
    set_inputs(monkeypatch, [PHONE, LOGIN_CODE])
    password_prompts = set_password(monkeypatch, PASSWORD)
    monkeypatch.setattr(FakeAuthClient, "code_error", error_cls(request=None))

    exit_code = await script.authorize(credentials(tmp_path))

    assert exit_code == 1
    client = fake_client.instances[0]
    assert client.authorized is False
    assert client.disconnected is True
    # При неверном коде пароль 2FA не запрашивается.
    assert password_prompts == []
    assert len(client.sign_in_calls) == 1
    out = capsys.readouterr().out
    assert "Неверный или просроченный код подтверждения" in out
    assert "Авторизация успешна" not in out
    assert LOGIN_CODE not in out
    assert PASSWORD not in out


async def test_authorize_empty_password_is_cancelled(
    fake_client: type[FakeAuthClient],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    set_inputs(monkeypatch, [PHONE, LOGIN_CODE])
    set_password(monkeypatch, "")

    exit_code = await script.authorize(credentials(tmp_path))

    assert exit_code == 1
    client = fake_client.instances[0]
    assert client.authorized is False
    assert client.disconnected is True
    # Второй sign_in с пустым паролем не вызывался.
    assert len(client.sign_in_calls) == 1
    out = capsys.readouterr().out
    assert "Пароль не введён. Авторизация отменена." in out
    assert "Авторизация успешна" not in out


async def test_authorize_invalid_password_is_reported_without_leaking(
    fake_client: type[FakeAuthClient],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    set_inputs(monkeypatch, [PHONE, LOGIN_CODE])
    set_password(monkeypatch, PASSWORD)
    monkeypatch.setattr(
        FakeAuthClient, "password_error", PasswordHashInvalidError(request=None)
    )

    exit_code = await script.authorize(credentials(tmp_path))

    assert exit_code == 1
    client = fake_client.instances[0]
    assert client.authorized is False
    assert client.disconnected is True
    assert len(client.sign_in_calls) == 2
    out = capsys.readouterr().out
    assert "Неверный пароль двухэтапной аутентификации" in out
    assert "Авторизация успешна" not in out
    assert PASSWORD not in out
    assert LOGIN_CODE not in out
    for path in tmp_path.rglob("*"):
        if path.is_file():
            content = path.read_bytes()
            assert PASSWORD.encode() not in content
            assert LOGIN_CODE.encode() not in content


def test_main_reports_config_error_without_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        script,
        "load_telethon_credentials",
        lambda *a, **k: (_ for _ in ()).throw(ConfigError("API_ID и API_HASH не заданы в .env")),
    )

    exit_code = script.main()

    assert exit_code == 2
    out = capsys.readouterr().out
    assert "Ошибка конфигурации" in out
    assert "API_ID и API_HASH не заданы в .env" in out
