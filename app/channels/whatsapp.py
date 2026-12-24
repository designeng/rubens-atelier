"""WhatsApp channel: the WhatsApp Business Platform's Cloud API.

A business may write first only with a template Meta has approved; free text is allowed just for
24 hours after the person's last message. So every event is sent as one template with four body
parameters: {{1}} status, {{2}} project, {{3}} story title, {{4}} details (README has its text).
"""

import re
from typing import Annotated, Any

import httpx
from pydantic import AfterValidator, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import DEFAULT_EVENTS, Channel, Event, describe, shorten

# A template body is limited to 1024 characters with the parameters filled in.
LIMITS = (40, 80, 200, 550)


def _phone(value: str) -> str:
    digits = re.sub(r"[\s()+-]", "", value)
    if not re.fullmatch(r"[1-9]\d{6,14}", digits):
        raise ValueError("a phone number must be in international format, e.g. +491701234567")
    return digits


class WhatsAppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HARNESS_WHATSAPP_", env_file=".env", extra="ignore", env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    token: str  # a system user's token with whatsapp_business_messaging
    phone_number_id: str = Field(pattern=r"^\d+$")  # the sender's id in the API, not its phone number
    recipients: list[Annotated[str, AfterValidator(_phone)]] = Field(min_length=1)
    template: str = "agent_harness_update"
    template_language: str = "en"  # exactly as approved: "en" and "en_US" are different
    events: list[Event] = DEFAULT_EVENTS
    api_url: str = "https://graph.facebook.com/v26.0"


def _parameter(text: str, limit: int) -> dict[str, str]:
    # The API rejects parameters that are empty or contain line breaks, tabs or runs of spaces.
    return {"type": "text", "text": shorten(" ".join(text.split()), limit) or "-"}


class WhatsApp(Channel):
    name = "whatsapp"
    secret_env = ("HARNESS_WHATSAPP_TOKEN",)

    def __init__(self, config: WhatsAppSettings):
        self.config = config
        self.events = config.events
        self.recipients = list(dict.fromkeys(config.recipients))

    async def send(
        self, client: httpx.AsyncClient, recipient: str, delivery_id: str, payload: dict[str, Any]
    ) -> str | None:
        m = describe(payload)
        values = (m.status, m.project, m.title, m.details)
        r = await client.post(
            f"{self.config.api_url}/{self.config.phone_number_id}/messages",
            headers={"authorization": f"Bearer {self.config.token}"},
            json={
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": recipient,
                "type": "template",
                "template": {
                    "name": self.config.template,
                    "language": {"code": self.config.template_language},
                    "components": [
                        {
                            "type": "body",
                            "parameters": [_parameter(v, n) for v, n in zip(values, LIMITS, strict=True)],
                        }
                    ],
                },
            },
        )
        return None if r.is_success else _error(r)


def _error(r: httpx.Response) -> str:
    """Meta's error code tells an unapproved template from an expired token; its text may quote the request."""
    try:
        return f"HTTP {r.status_code}, code {int(r.json()['error']['code'])}"
    except (ValueError, KeyError, TypeError):
        return f"HTTP {r.status_code}"


def create() -> WhatsApp:
    return WhatsApp(WhatsAppSettings())  # type: ignore[call-arg]
