"""Meta WhatsApp Cloud API adapter: webhook verification, parsing and sending.

This module is provider glue only. It knows nothing about bookings or tenants;
the Flask route and the background job wire it to ``ConversationService``.

Configuration (environment):
    META_VERIFY_TOKEN       Shared string typed into the Meta webhook config (GET handshake).
    META_APP_SECRET         App secret used to verify ``X-Hub-Signature-256`` on every POST.
    META_ACCESS_TOKEN       Long-lived System User token with ``whatsapp_business_messaging``.
    META_GRAPH_API_VERSION  Graph API version, e.g. ``v23.0`` (check Meta's currently supported versions).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any

import requests

logger = logging.getLogger(__name__)

PROVIDER = "meta"
DEFAULT_GRAPH_VERSION = "v23.0"
GRAPH_BASE_URL = "https://graph.facebook.com"
MAX_TEXT_LENGTH = 4096  # WhatsApp text message body limit
SEND_ATTEMPTS = 3
SEND_TIMEOUT_SECONDS = 10
UNSUPPORTED_MESSAGE = "Sorry, I can only read text messages at the moment. Please type your message."


class MetaSendError(RuntimeError):
    """Raised when the Graph API refuses or fails to deliver a message."""


@dataclass(frozen=True)
class InboundMessage:
    """One customer message extracted from a Meta webhook payload."""

    message_id: str
    wa_id: str  # the customer's WhatsApp id: digits, no '+'
    phone_number_id: str  # the business number the customer wrote to (routes the tenant)
    text: str  # empty for unsupported message types
    supported: bool = True

    @property
    def customer_phone(self) -> str:
        """Customer identity in the same format Twilio uses, so one number is one customer."""
        return customer_phone(self.wa_id)


def customer_phone(wa_id: str) -> str:
    digits = re.sub(r"\D", "", wa_id or "")
    return f"whatsapp:+{digits}" if digits else ""


def wa_id_from_customer_phone(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")


# -- webhook verification ------------------------------------------------------
def verification_challenge(args: Any, verify_token: str | None) -> str | None:
    """Return the ``hub.challenge`` to echo when the GET handshake is valid, else None.

    Fails closed: with no configured token nothing can be verified.
    """
    if not verify_token:
        return None
    if args.get("hub.mode") != "subscribe":
        return None
    supplied = args.get("hub.verify_token") or ""
    if not hmac.compare_digest(supplied.encode("utf-8"), verify_token.encode("utf-8")):
        return None
    return args.get("hub.challenge")


def is_valid_signature(raw_body: bytes, header: str | None, app_secret: str | None) -> bool:
    """Check ``X-Hub-Signature-256`` (``sha256=<hex HMAC of the raw body>``).

    Must be computed over the exact raw bytes Meta sent, before any JSON parsing.
    Fails closed when the secret or header is missing.
    """
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header[len("sha256="):], expected)


# -- payload parsing -----------------------------------------------------------
def parse_inbound(payload: Any) -> list[InboundMessage]:
    """Extract customer messages from a webhook payload.

    Ignores delivery/read status updates and anything that is not a message.
    Tolerates unexpected shapes by skipping them instead of raising.
    """
    messages: list[InboundMessage] = []
    if not isinstance(payload, dict):
        return messages
    for entry in payload.get("entry") or []:
        for change in (entry or {}).get("changes") or []:
            if (change or {}).get("field") not in (None, "messages"):
                continue
            value = (change or {}).get("value") or {}
            phone_number_id = str((value.get("metadata") or {}).get("phone_number_id") or "")
            for raw in value.get("messages") or []:
                message_id = str((raw or {}).get("id") or "")
                wa_id = re.sub(r"\D", "", str((raw or {}).get("from") or ""))
                if not message_id or not wa_id or not phone_number_id:
                    continue
                body = ((raw.get("text") or {}).get("body") or "").strip() if raw.get("type") == "text" else ""
                messages.append(
                    InboundMessage(
                        message_id=message_id,
                        wa_id=wa_id,
                        phone_number_id=phone_number_id,
                        text=body,
                        supported=bool(body),
                    )
                )
    return messages


# -- sending -------------------------------------------------------------------
def send_text(
    phone_number_id: str,
    to_wa_id: str,
    body: str,
    *,
    access_token: str | None = None,
    api_version: str | None = None,
    http: Any = requests,
    sleep=time.sleep,
) -> str | None:
    """Send a text message through the Graph API; return the new message id.

    Retries timeouts, connection errors, 429 and 5xx with backoff. Any other
    4xx (bad token, number not in the 24h window, invalid recipient) is
    permanent and raises immediately. Raises :class:`MetaSendError` on failure.
    """
    token = access_token or os.getenv("META_ACCESS_TOKEN")
    if not token:
        raise MetaSendError("META_ACCESS_TOKEN is not configured")
    version = api_version or os.getenv("META_GRAPH_API_VERSION") or DEFAULT_GRAPH_VERSION
    url = f"{GRAPH_BASE_URL}/{version}/{phone_number_id}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "to": wa_id_from_customer_phone(to_wa_id),
        "type": "text",
        "text": {"body": (body or "")[:MAX_TEXT_LENGTH], "preview_url": False},
    }
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    last_error = "unknown error"
    for attempt in range(1, SEND_ATTEMPTS + 1):
        try:
            response = http.post(url, headers=headers, json=payload, timeout=SEND_TIMEOUT_SECONDS)
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_error = f"{type(exc).__name__}"
        else:
            if response.status_code < 300:
                try:
                    return ((response.json().get("messages") or [{}])[0]).get("id")
                except ValueError:
                    return None
            last_error = f"HTTP {response.status_code} {_error_summary(response)}"
            if response.status_code != 429 and response.status_code < 500:
                raise MetaSendError(last_error)
        if attempt < SEND_ATTEMPTS:
            sleep(2 ** (attempt - 1))
    raise MetaSendError(f"Graph API send failed after {SEND_ATTEMPTS} attempts: {last_error}")


def _error_summary(response: Any) -> str:
    """Graph error message without echoing the request (never includes tokens)."""
    try:
        error = (response.json() or {}).get("error") or {}
        return f"code={error.get('code')} message={str(error.get('message'))[:200]}"
    except ValueError:
        return ""
