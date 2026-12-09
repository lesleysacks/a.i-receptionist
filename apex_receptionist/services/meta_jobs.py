"""Background job: answer one inbound Meta WhatsApp message.

Runs in an RQ worker (or inline when Redis is not configured). The webhook
request only verifies, dedupes and enqueues, so Meta gets its 200 quickly and
a slow LLM call can never trigger a webhook retry (and a duplicate reply).

``ConversationService.handle`` advances the booking state machine, so this job
must not be re-run after it has produced a reply. Send failures are therefore
retried *inside* ``send_text`` and never by re-queueing this job.
"""

from __future__ import annotations

import logging
import threading

from apex_receptionist.adapters.meta_whatsapp import (
    UNSUPPORTED_MESSAGE,
    MetaSendError,
    customer_phone,
    send_text,
)

logger = logging.getLogger(__name__)

_service = None
_service_lock = threading.Lock()


def _conversation_service():
    """Build the conversation service once per process (worker independent of the web app)."""
    global _service
    with _service_lock:
        if _service is None:
            from apex_receptionist.services.ai_service import AIService
            from apex_receptionist.services.conversation_service import ConversationService
            from apex_receptionist.services.jobs import enqueue_owner_notification

            def notify_owner(business, booking) -> None:
                enqueue_owner_notification(booking.id)

            _service = ConversationService(ai_service=AIService(), notifier=notify_owner)
        return _service


def _mask(value: str) -> str:
    return f"***{value[-4:]}" if value else "<unknown>"


def process_meta_message(business_id: int, wa_id: str, text: str, phone_number_id: str, supported: bool = True) -> str:
    """Produce the reply for one inbound message and deliver it. Returns an outcome string."""
    if supported:
        reply = _conversation_service().handle(business_id, customer_phone(wa_id), text)
    else:
        reply = UNSUPPORTED_MESSAGE
    try:
        send_text(phone_number_id, wa_id, reply)
    except MetaSendError as exc:
        logger.error("meta_reply: delivery failed business_id=%s to=%s: %s", business_id, _mask(wa_id), exc)
        return "send_failed"
    logger.info("meta_reply: sent business_id=%s to=%s", business_id, _mask(wa_id))
    return "sent"
