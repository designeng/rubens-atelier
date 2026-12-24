"""python -m app.chat: the bot through which colleagues talk to virtual employees."""

import asyncio
import contextlib
import logging
import os
import signal
import socket

import httpx
from redis.asyncio import Redis

from .. import stored_secrets, toolbox
from ..config import settings
from ..db import Database
from ..store import TaskStore
from .service import BOT_KEY, ChatService
from .telegram import Telegram, TelegramBotSettings, TelegramError

log = logging.getLogger("app.chat")

LOCK, LOCK_TTL = "harness:chat:lock", 30
WATCH_SECONDS = 5  # how soon a token saved on the board is picked up


async def _hold_lock(redis: Redis, owner: str) -> None:
    """Two bots would take each other's messages and answer twice. Ends the process if lost."""
    while True:
        await asyncio.sleep(LOCK_TTL / 3)
        if await redis.get(LOCK) != owner:
            raise RuntimeError("another chat process has taken over")
        await redis.expire(LOCK, LOCK_TTL)


async def _serve(db: Database, redis: Redis, bot: Telegram, owner: str) -> None:
    """Talk through one bot until cancelled."""
    await redis.set(BOT_KEY, bot.invite_url("") or "")
    service = ChatService(db, TaskStore(redis), bot, owner)
    log.info("chat: @%s is listening", bot.username)
    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(service.receive_loop())
            group.create_task(service.answer_loop())
            group.create_task(service.deliver_loop())
    finally:
        await service.finish_executing()


async def _saved_token(db: Database) -> str | None:
    return (await stored_secrets.find(db, stored_secrets.TELEGRAM_TOKEN))[1]


async def _bot_loop(db: Database, redis: Redis, config: TelegramBotSettings, owner: str) -> None:
    """Run the bot of the environment's token; without one, of the token saved on the board, starting
    over when that is replaced or removed."""
    if config.token:
        bot = Telegram(config)
        try:
            await bot.start()
            await _serve(db, redis, bot, owner)
        finally:
            await bot.aclose()
        return
    waiting = False
    while True:
        token = await _saved_token(db)
        if not token:
            if not waiting:
                log.info("chat: waiting for a bot token to be saved on the board")
                await redis.delete(BOT_KEY)  # invites must not link to the removed bot
            waiting = True
            await asyncio.sleep(WATCH_SECONDS)
            continue
        waiting = False
        bot = Telegram(config.model_copy(update={"token": token}))
        session: asyncio.Task | None = None
        try:
            try:
                await bot.start()
            except (TelegramError, httpx.HTTPError) as e:  # revoked, or no network: try again
                log.error("chat: the bot did not start: %s", e if isinstance(e, TelegramError) else type(e).__name__)
                await asyncio.sleep(WATCH_SECONDS)
                continue
            session = asyncio.create_task(_serve(db, redis, bot, owner))
            while not session.done():
                await asyncio.wait({session}, timeout=WATCH_SECONDS)
                if not session.done() and await _saved_token(db) != token:
                    log.info("chat: the saved bot token changed, starting over")
                    break
            if session.done():
                await session  # it only ends by failing
        finally:
            if session and not session.done():
                session.cancel()
                await asyncio.gather(session, return_exceptions=True)
            await bot.aclose()


async def run() -> None:
    owner = f"chat:{socket.gethostname()}:{os.getpid()}"
    config = TelegramBotSettings()
    if not config.token and not settings.secrets_key:
        raise SystemExit("set HARNESS_TELEGRAM_TOKEN, or HARNESS_SECRETS_KEY and save the bot token on the board")
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    db = Database(settings.database_url)
    # Agents' processes inherit the environment; everything here has read its settings by now.
    for name in [n for n in os.environ if n.startswith("HARNESS_")]:
        del os.environ[name]
    for connector in toolbox.plugins.values():
        for name in connector.secret_env:
            os.environ.pop(name, None)
    try:
        while not await redis.set(LOCK, owner, nx=True, ex=LOCK_TTL):
            log.info("another chat process is running, waiting for it to stop")
            await asyncio.sleep(5)
        async with asyncio.TaskGroup() as group:
            group.create_task(_hold_lock(redis, owner))
            group.create_task(_bot_loop(db, redis, config, owner))
    finally:
        if await redis.get(LOCK) == owner:
            await redis.delete(LOCK)
        await db.dispose()
        await redis.aclose()


async def main() -> None:
    task = asyncio.create_task(run())
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, task.cancel)
    with contextlib.suppress(asyncio.CancelledError):
        await task


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs URLs, and Telegram's hold the token
    asyncio.run(main())
