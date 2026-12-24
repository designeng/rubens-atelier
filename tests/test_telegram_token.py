import asyncio
import stat

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app import config, stored_secrets, telegram_api
from app.channels import telegram
from app.chat import __main__ as chat_main
from app.chat.telegram import TelegramBotSettings
from app.config import settings
from app.db import StoredSecret

TOKEN = "123456:" + "a" * 31 + "WXYZ"
AUTH = {"authorization": "Bearer api-t0ken"}
URL = "/settings/telegram"


@pytest.fixture
def ready(monkeypatch):
    """Everything saving a token needs, and a Telegram that knows the bot."""
    monkeypatch.setattr(settings, "api_token", "api-t0ken")
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())
    monkeypatch.setitem(TelegramBotSettings.model_config, "env_file", None)  # a local .env may hold a token

    async def username(token):
        return "atelier_bot"

    monkeypatch.setattr(telegram_api, "bot_username", username)


async def test_a_saved_token_is_encrypted_and_never_returned(client, db, ready):
    saved = client.put(URL, json={"token": TOKEN}, headers=AUTH)

    assert saved.status_code == 200, saved.text
    assert saved.json()["bot"] == "atelier_bot" and saved.json()["source"] == "saved"
    read = client.get(URL, headers=AUTH)
    assert read.json()["hint"] == "WXYZ"
    assert TOKEN not in saved.text + read.text
    async with db.session() as s:
        row = await s.scalar(select(StoredSecret))
    assert TOKEN not in row.ciphertext
    assert await stored_secrets.telegram_token_once() == TOKEN

    assert client.delete(URL, headers=AUTH).status_code == 204
    assert client.get(URL, headers=AUTH).json()["source"] == "none"


@pytest.mark.parametrize("missing", ["api_token", "secrets_key"])
def test_saving_needs_both_server_settings(client, ready, monkeypatch, missing):
    monkeypatch.setattr(settings, missing, "")

    r = client.put(URL, json={"token": TOKEN}, headers=AUTH)

    assert r.status_code == 409 and f"HARNESS_{missing.upper()}" in r.json()["detail"]


def test_the_environment_wins(client, ready, monkeypatch):
    monkeypatch.setenv("HARNESS_TELEGRAM_TOKEN", TOKEN)

    assert client.put(URL, json={"token": TOKEN}, headers=AUTH).status_code == 409
    assert client.get(URL, headers=AUTH).json()["source"] == "env"


def test_something_that_is_no_token_is_refused(client, ready):
    r = client.put(URL, json={"token": "1:x/../../getMe"}, headers=AUTH)

    assert r.status_code == 422


def test_the_token_needs_the_api_token(client, ready):
    assert client.put(URL, json={"token": TOKEN}).status_code == 401
    assert client.get(URL).status_code == 401


async def test_another_key_cannot_read_it(db, ready, monkeypatch):
    await stored_secrets.save(db, stored_secrets.TELEGRAM_TOKEN, TOKEN)
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())

    assert await stored_secrets.telegram_token_once() is None


def test_the_channel_needs_a_token_or_a_key(monkeypatch):
    monkeypatch.setattr(settings, "secrets_key", "")
    with pytest.raises(ValueError, match="HARNESS_SECRETS_KEY"):
        telegram.TelegramSettings(_env_file=None, chat_ids=[1])


async def test_the_bot_starts_over_when_the_saved_token_changes(db, redis, ready, monkeypatch):
    started, stopped = asyncio.Queue(), []

    async def start(self):
        self.username = "bot"

    async def serve(db, redis, bot, owner):
        await started.put(bot._bot_id)
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(bot._bot_id)

    monkeypatch.setattr(chat_main.Telegram, "start", start)
    monkeypatch.setattr(chat_main, "_serve", serve)
    monkeypatch.setattr(chat_main, "WATCH_SECONDS", 0.01)
    loop = asyncio.create_task(chat_main._bot_loop(db, redis, TelegramBotSettings(), "me"))
    try:
        async with asyncio.timeout(5):
            await stored_secrets.save(db, stored_secrets.TELEGRAM_TOKEN, TOKEN)
            assert await started.get() == "123456"
            await stored_secrets.save(db, stored_secrets.TELEGRAM_TOKEN, "999" + TOKEN[6:])
            assert await started.get() == "999"
            assert stopped == ["123456"]
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
    assert stopped == ["123456", "999"]


def test_env_file_is_left_to_its_owner(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("")
    env.chmod(0o644)
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)

    config.restrict_env_files()

    assert stat.S_IMODE(env.stat().st_mode) == 0o600
