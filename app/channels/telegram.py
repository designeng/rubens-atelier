"""Telegram channel: messages from a bot (Bot API, sendMessage).

One way only: requests are answered on the board. Answering from the chat would need an endpoint
for the bot's updates and a check of who is allowed to answer.
"""

from typing import Any

import httpx
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .. import stored_secrets
from ..config import settings
from . import DEFAULT_EVENTS, Channel, Event, describe, shorten

MAX_TEXT = 4096


class TelegramSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HARNESS_TELEGRAM_", env_file=".env", extra="ignore", env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    token: str = ""  # from @BotFather; empty = the one saved on the board
    chat_ids: list[int | str] = Field(min_length=1)  # a person, a group (negative) or "@channel"
    events: list[Event] = DEFAULT_EVENTS
    api_url: str = "https://api.telegram.org"

    @model_validator(mode="after")
    def _check_token(self) -> "TelegramSettings":
        if not self.token and not settings.secrets_key:
            raise ValueError(
                "set HARNESS_TELEGRAM_TOKEN, or HARNESS_SECRETS_KEY and save the bot token on the board"
            )
        return self


class Telegram(Channel):
    name = "telegram"
    secret_env = ("HARNESS_TELEGRAM_TOKEN",)

    def __init__(self, config: TelegramSettings):
        self.config = config
        self.events = config.events
        self.recipients = list(dict.fromkeys(str(c) for c in config.chat_ids))

    async def send(
        self, client: httpx.AsyncClient, recipient: str, delivery_id: str, payload: dict[str, Any]
    ) -> str | None:
        token = self.config.token or await stored_secrets.telegram_token_once()
        if not token:
            return "no bot token is saved"
        m = describe(payload)
        text = f"{m.status}: {m.title}\nProject: {m.project}\n\n{m.details}".rstrip()
        # Plain text, no parse_mode: a title is somebody else's text and must not become markup.
        r = await client.post(
            f"{self.config.api_url}/bot{token}/sendMessage",
            json={"chat_id": recipient, "text": shorten(text, MAX_TEXT), "link_preview_options": {"is_disabled": True}},
        )
        return None if r.is_success else f"HTTP {r.status_code}"


def create() -> Telegram:
    return Telegram(TelegramSettings())  # type: ignore[call-arg]
