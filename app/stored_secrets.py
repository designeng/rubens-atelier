"""Secrets a person saves on the board instead of putting them into the environment.

Encrypted in the database with HARNESS_SECRETS_KEY, so the database and its backups alone give nothing
away. The API never returns a saved value. A variable in the environment wins over a saved one.
"""

import logging

from cryptography.fernet import Fernet, InvalidToken

from .config import settings
from .db import Database, StoredSecret, utcnow

log = logging.getLogger(__name__)

TELEGRAM_TOKEN = "telegram_token"


async def save(db: Database, name: str, value: str) -> None:
    ciphertext = Fernet(settings.secrets_key).encrypt(value.encode()).decode()
    async with db.session() as s:
        await s.merge(StoredSecret(name=name, ciphertext=ciphertext, hint=value[-4:], updated_at=utcnow()))
        await s.commit()


async def delete(db: Database, name: str) -> None:
    async with db.session() as s:
        if row := await s.get(StoredSecret, name):
            await s.delete(row)
            await s.commit()


async def find(db: Database, name: str) -> tuple[StoredSecret | None, str | None]:
    """What is saved under `name` and its value; no value if the key doesn't open it (or there is none)."""
    async with db.session() as s:
        row = await s.get(StoredSecret, name)
    if row is None or not settings.secrets_key:
        return row, None
    try:
        return row, Fernet(settings.secrets_key).decrypt(row.ciphertext.encode()).decode()
    except InvalidToken:
        log.error("the saved %s can't be read with this HARNESS_SECRETS_KEY: save it again", name)
        return row, None


async def telegram_token_once() -> str | None:
    """The saved bot token, for a caller that has no database at hand (a notification channel)."""
    db = Database(settings.database_url)
    try:
        return (await find(db, TELEGRAM_TOKEN))[1]
    finally:
        await db.dispose()
