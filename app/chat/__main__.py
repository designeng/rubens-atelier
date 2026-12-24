"""python -m app.chat: the bot through which colleagues talk to virtual employees."""

import asyncio
import contextlib
import logging
import os
import signal
import socket

from redis.asyncio import Redis

from .. import toolbox
from ..config import settings
from ..db import Database
from ..store import TaskStore
from .service import BOT_KEY, ChatService
from .telegram import Telegram, TelegramBotSettings

log = logging.getLogger("app.chat")

LOCK, LOCK_TTL = "harness:chat:lock", 30


async def _hold_lock(redis: Redis, owner: str) -> None:
    """Two bots would take each other's messages and answer twice. Ends the process if lost."""
    while True:
        await asyncio.sleep(LOCK_TTL / 3)
        if await redis.get(LOCK) != owner:
            raise RuntimeError("another chat process has taken over")
        await redis.expire(LOCK, LOCK_TTL)


async def run() -> None:
    owner = f"chat:{socket.gethostname()}:{os.getpid()}"
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    db, bot = Database(settings.database_url), Telegram(TelegramBotSettings())  # type: ignore[call-arg]
    # Agents' processes inherit the environment; everything here has read its settings by now.
    for name in [n for n in os.environ if n.startswith("HARNESS_")]:
        del os.environ[name]
    for connector in toolbox.plugins.values():
        for name in connector.secret_env:
            os.environ.pop(name, None)
    service: ChatService | None = None
    try:
        while not await redis.set(LOCK, owner, nx=True, ex=LOCK_TTL):
            log.info("another chat process is running, waiting for it to stop")
            await asyncio.sleep(5)
        await bot.start()
        await redis.set(BOT_KEY, bot.invite_url("") or "")
        service = ChatService(db, TaskStore(redis), bot, owner)
        log.info("chat: @%s is listening", bot.username)
        async with asyncio.TaskGroup() as group:
            group.create_task(_hold_lock(redis, owner))
            group.create_task(service.receive_loop())
            group.create_task(service.answer_loop())
            group.create_task(service.deliver_loop())
    finally:
        if service:
            await service.finish_executing()
        if await redis.get(LOCK) == owner:
            await redis.delete(LOCK)
        await bot.aclose()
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
