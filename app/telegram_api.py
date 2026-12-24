"""The Telegram bot's token in the HTTP API: see where it comes from, save one, remove it.

Whoever holds the token reads what people write to the bot and answers in its name, so saving it needs
HARNESS_API_TOKEN even from this machine, and nothing here ever returns it.
"""

import re
from datetime import datetime
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, SecretStr

from . import stored_secrets
from .board_api.deps import Db
from .chat.telegram import Telegram, TelegramBotSettings, TelegramError
from .config import settings
from .stored_secrets import TELEGRAM_TOKEN

router = APIRouter(prefix="/settings/telegram")

# Strict, because the token becomes part of the URL it is sent to.
TOKEN = re.compile(r"\d{1,20}:[A-Za-z0-9_-]{30,100}")


class TelegramTokenOut(BaseModel):
    # env: HARNESS_TELEGRAM_TOKEN, which wins. unreadable: saved, but HARNESS_SECRETS_KEY doesn't open it.
    source: Literal["env", "saved", "unreadable", "none"]
    hint: str | None = None  # the last characters of the saved one
    updated_at: datetime | None = None
    blocked: str | None  # why a token can't be saved here; null if it can


class TelegramTokenIn(BaseModel):
    token: SecretStr


class TelegramTokenSaved(TelegramTokenOut):
    bot: str  # its username, as Telegram reports it


def _blocked() -> str | None:
    if TelegramBotSettings().token:
        return "HARNESS_TELEGRAM_TOKEN is set in the server's environment and wins. Remove it there first."
    needed = {"HARNESS_API_TOKEN": settings.api_token, "HARNESS_SECRETS_KEY": settings.secrets_key}
    missing = [name for name, value in needed.items() if not value]
    if missing:
        return f"Set {' and '.join(missing)} in the server's environment and restart to save a token here."
    return None


@router.get("")
async def get_token(db: Db) -> TelegramTokenOut:
    row, value = await stored_secrets.find(db, TELEGRAM_TOKEN)
    if TelegramBotSettings().token:
        source = "env"
    else:
        source = "none" if row is None else "saved" if value else "unreadable"
    return TelegramTokenOut(
        source=source,
        hint=row.hint if row and source == "saved" else None,
        updated_at=row.updated_at if row and source != "env" else None,
        blocked=_blocked(),
    )


async def bot_username(token: str) -> str:
    bot = Telegram(TelegramBotSettings(token=token))
    try:
        await bot.start()
    finally:
        await bot.aclose()
    return bot.username or ""


@router.put("")
async def save_token(body: TelegramTokenIn, db: Db) -> TelegramTokenSaved:
    """Check the token with Telegram and save it. `make chat` picks it up within seconds."""
    if reason := _blocked():
        raise HTTPException(status.HTTP_409_CONFLICT, reason)
    token = body.token.get_secret_value().strip()
    if not TOKEN.fullmatch(token):
        detail = "not a bot token: @BotFather gives one as 123456:ABC…"
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail)
    try:
        username = await bot_username(token)
    except TelegramError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Telegram refused the token: {e}") from None
    except httpx.HTTPError as e:  # its text may hold the URL, and the URL the token
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Telegram is unreachable: {type(e).__name__}") from None
    await stored_secrets.save(db, TELEGRAM_TOKEN, token)
    return TelegramTokenSaved(**(await get_token(db)).model_dump(), bot=username)


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def delete_token(db: Db) -> None:
    if not settings.api_token:
        raise HTTPException(status.HTTP_409_CONFLICT, "Set HARNESS_API_TOKEN to change the saved token.")
    await stored_secrets.delete(db, TELEGRAM_TOKEN)
