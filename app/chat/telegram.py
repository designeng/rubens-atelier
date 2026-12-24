"""Telegram bot by long polling (Bot API, getUpdates): needs no public address, only one process
may do it, and not while the bot has a webhook set."""

import logging
from collections.abc import Sequence
from typing import Any

import httpx
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import Button, Incoming, MessengerError, Press, SendError

log = logging.getLogger(__name__)

POLL_SECONDS = 50


class TelegramBotSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HARNESS_TELEGRAM_", env_file=".env", extra="ignore", env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    # The bot of the notification channel will do. Empty = the one saved on the board.
    token: str = ""
    api_url: str = "https://api.telegram.org"


class TelegramError(MessengerError):
    """Without the URL: it holds the token."""

    def __init__(self, method: str, status: int, body: dict[str, Any]):
        super().__init__(f"{method}: HTTP {status} {str(body.get('description') or '')[:200]}")
        self.status = status
        self.retry_after = (body.get("parameters") or {}).get("retry_after")


class Telegram:
    name = "telegram"
    max_text = 4096

    def __init__(self, config: TelegramBotSettings, transport: httpx.AsyncBaseTransport | None = None):
        self._base = f"{config.api_url}/bot{config.token}"
        self._bot_id = config.token.partition(":")[0]
        self._http = httpx.AsyncClient(transport=transport, timeout=10)
        self._offset: int | None = None
        self.username: str | None = None

    async def start(self) -> None:
        self.username = (await self._call("getMe"))["username"]

    async def aclose(self) -> None:
        await self._http.aclose()

    async def receive(self) -> Sequence[Incoming | Press]:
        params: dict[str, Any] = {"timeout": POLL_SECONDS, "allowed_updates": ["message", "callback_query"]}
        if self._offset is not None:
            params["offset"] = self._offset
        updates = await self._call("getUpdates", params, timeout=POLL_SECONDS + 10)
        if updates:
            self._offset = max(u["update_id"] for u in updates) + 1
        return [m for u in updates if (m := self._incoming(u) or self._press(u))]

    async def send(self, chat_id: str, text: str, buttons: Sequence[Button] = ()) -> None:
        # Plain text, no parse_mode: half-valid Markdown would be refused.
        body: dict[str, Any] = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
        if buttons:
            row = [{"text": b.label, "callback_data": b.data} for b in buttons]
            body["reply_markup"] = {"inline_keyboard": [row]}
        try:
            await self._call("sendMessage", body)
        except TelegramError as e:
            # 403: the person blocked the bot. Other 4xx but 429 won't pass a second time either.
            permanent = 400 <= e.status < 500 and e.status != 429
            raise SendError(str(e), permanent=permanent, retry_after=e.retry_after) from None
        except httpx.HTTPError as e:
            raise SendError(type(e).__name__) from None

    async def acknowledge(self, press: Press, text: str, *, close: bool) -> None:
        calls: list[tuple[str, dict[str, Any]]] = [
            ("answerCallbackQuery", {"callback_query_id": press.id, "text": text[:200]})
        ]
        if close:
            message = {"chat_id": press.chat_id, "message_id": int(press.message_id)}
            calls.append(("editMessageReplyMarkup", message | {"reply_markup": {"inline_keyboard": []}}))
        for method, body in calls:
            try:
                await self._call(method, body)
            except (TelegramError, httpx.HTTPError) as e:  # e.g. the press is too old to answer
                log.info("%s", e if isinstance(e, TelegramError) else f"{method}: {type(e).__name__}")

    async def typing(self, chat_id: str) -> None:
        await self._call("sendChatAction", {"chat_id": chat_id, "action": "typing"})

    def invite_url(self, code: str) -> str | None:
        return f"https://t.me/{self.username}?start={code}" if self.username else None

    async def _call(self, method: str, body: dict[str, Any] | None = None, timeout: float = 10) -> Any:
        r = await self._http.post(f"{self._base}/{method}", json=body or {}, timeout=timeout)
        try:
            data = r.json()
        except ValueError:
            data = {}
        if not r.is_success or not data.get("ok"):
            raise TelegramError(method, r.status_code, data)
        return data["result"]

    def _incoming(self, update: dict[str, Any]) -> Incoming | None:
        message = update.get("message") or {}
        sender, chat = message.get("from"), message.get("chat")
        if not sender or not chat or sender.get("is_bot"):
            return None
        name = " ".join(filter(None, (sender.get("first_name"), sender.get("last_name"))))
        return Incoming(
            # Message ids are the bot's own: after a change of bots they start over.
            external_id=f"{self._bot_id}:{message['message_id']}",
            chat_id=str(chat["id"]),
            sender_id=str(sender["id"]),
            sender_name=name.replace("\0", "")[:100] or "?",
            language=str(sender.get("language_code") or "")[:10],
            text=message["text"].replace("\0", "") if "text" in message else None,  # Postgres takes no NUL
            private=chat.get("type") == "private",
        )

    def _press(self, update: dict[str, Any]) -> Press | None:
        query = update.get("callback_query") or {}
        sender, message = query.get("from"), query.get("message")
        if not sender or not message or "data" not in query:
            return None
        return Press(
            id=str(query["id"]),
            chat_id=str(message["chat"]["id"]),
            message_id=str(message["message_id"]),
            sender_id=str(sender["id"]),
            language=str(sender.get("language_code") or "")[:10],
            data=str(query["data"]),
            private=message["chat"].get("type") == "private",
        )
