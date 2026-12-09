"""Meta WhatsApp Cloud API: handshake, signature, idempotency, routing, sending."""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest
import requests
from sqlalchemy import func, select

from apex_receptionist.adapters import meta_whatsapp
from apex_receptionist.adapters.meta_whatsapp import MetaSendError, parse_inbound, send_text
from apex_receptionist.models.conversation import Conversation
from apex_receptionist.models.processed_webhook import ProcessedWebhook
from apex_receptionist.services.business_service import BusinessService, ValidationError
from database import get_session

APP_SECRET = "meta-app-secret"
VERIFY_TOKEN = "meta-verify-token"
PHONE_ID = "109876543210"
CUSTOMER = "27831234567"


@pytest.fixture(autouse=True)
def meta_env(monkeypatch):
    monkeypatch.setenv("META_APP_SECRET", APP_SECRET)
    monkeypatch.setenv("META_VERIFY_TOKEN", VERIFY_TOKEN)
    monkeypatch.setenv("META_ACCESS_TOKEN", "EAAtest-token")


@pytest.fixture
def sent(monkeypatch):
    """Capture outbound Graph API sends made by the background job."""
    calls: list[tuple] = []

    def fake_send(phone_number_id, to, body, **kwargs):
        calls.append((phone_number_id, to, body))
        return "wamid.out"

    monkeypatch.setattr("apex_receptionist.services.meta_jobs.send_text", fake_send)
    return calls


@pytest.fixture
def business_id(make_business):
    bid = make_business(name="Meta Co", services=["PLC Programming"])
    BusinessService.update_business(bid, {"meta_phone_number_id": PHONE_ID})
    return bid


@pytest.fixture
def client(business_id):
    import app as app_module

    app_module.app.config.update(TESTING=True)
    return app_module.app.test_client()


def _payload(*messages, phone_id=PHONE_ID):
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WABA",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": "27820000000", "phone_number_id": phone_id},
                    "contacts": [{"profile": {"name": "Jane"}, "wa_id": CUSTOMER}],
                    "messages": list(messages),
                },
            }],
        }],
    }


def _text(message_id="wamid.A1", body="hello", wa_id=CUSTOMER):
    return {"from": wa_id, "id": message_id, "timestamp": "1", "type": "text", "text": {"body": body}}


def _sign(raw: bytes, secret=APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def _post(client, payload, signature=True):
    raw = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if signature is True:
        headers["X-Hub-Signature-256"] = _sign(raw)
    elif signature:
        headers["X-Hub-Signature-256"] = signature
    return client.post("/webhooks/meta", data=raw, headers=headers)


# -- GET handshake -----------------------------------------------------------------
def test_handshake_echoes_challenge(client):
    resp = client.get("/webhooks/meta", query_string={
        "hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "12345"})
    assert resp.status_code == 200 and resp.get_data(as_text=True) == "12345"


@pytest.mark.parametrize("params", [
    {"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "1"},
    {"hub.mode": "unsubscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "1"},
    {"hub.challenge": "1"},
])
def test_handshake_rejects_bad_requests(client, params):
    assert client.get("/webhooks/meta", query_string=params).status_code == 403


def test_handshake_fails_closed_without_configured_token(client, monkeypatch):
    monkeypatch.delenv("META_VERIFY_TOKEN")
    resp = client.get("/webhooks/meta", query_string={
        "hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "1"})
    assert resp.status_code == 403


# -- POST signature ----------------------------------------------------------------
def test_unsigned_and_badly_signed_posts_are_rejected(client, sent):
    payload = _payload(_text())
    assert _post(client, payload, signature=False).status_code == 403
    assert _post(client, payload, signature="sha256=" + "0" * 64).status_code == 403
    assert _post(client, payload, signature=_sign(json.dumps(payload).encode(), secret="other")).status_code == 403
    assert sent == []


def test_post_fails_closed_without_app_secret(client, sent, monkeypatch):
    monkeypatch.delenv("META_APP_SECRET")
    assert _post(client, _payload(_text()), signature=_sign(b"", secret="")).status_code == 403
    assert sent == []


def test_signature_covers_raw_bytes(client, sent):
    raw = json.dumps(_payload(_text())).encode()
    tampered = raw.replace(b"hello", b"hullo")
    resp = client.post("/webhooks/meta", data=tampered, headers={
        "Content-Type": "application/json", "X-Hub-Signature-256": _sign(raw)})
    assert resp.status_code == 403 and sent == []


# -- message handling --------------------------------------------------------------
def test_text_message_gets_a_reply_to_the_right_number(client, sent, business_id):
    resp = _post(client, _payload(_text(body="book")))
    assert resp.status_code == 200
    assert len(sent) == 1
    phone_id, to, body = sent[0]
    assert (phone_id, to) == (PHONE_ID, CUSTOMER) and body
    with get_session() as session:
        rows = session.scalars(select(Conversation).where(Conversation.business_id == business_id)).all()
    assert {row.role for row in rows} == {"user", "assistant"}


def test_booking_conversation_spans_messages_and_uses_unified_customer_identity(client, sent, business_id):
    _post(client, _payload(_text("wamid.1", "book")))
    _post(client, _payload(_text("wamid.2", "Jane Doe")))
    assert len(sent) == 2 and "Jane" in sent[1][2]
    from apex_receptionist.models.customer import Customer

    with get_session() as session:
        phones = session.scalars(select(Customer.phone).where(Customer.business_id == business_id)).all()
    assert phones == [f"whatsapp:+{CUSTOMER}"]


def test_duplicate_delivery_is_processed_once(client, sent):
    payload = _payload(_text("wamid.DUP", "book"))
    assert _post(client, payload).status_code == 200
    assert _post(client, payload).status_code == 200
    assert len(sent) == 1
    with get_session() as session:
        count = session.scalar(select(func.count()).select_from(ProcessedWebhook).where(
            ProcessedWebhook.provider == "meta"))
    assert count == 1


def test_multiple_messages_in_one_payload_are_all_handled(client, sent):
    _post(client, _payload(_text("wamid.M1", "hi", wa_id="27830000001"), _text("wamid.M2", "hi", wa_id="27830000002")))
    assert sorted(call[1] for call in sent) == ["27830000001", "27830000002"]


def test_status_updates_are_ignored(client, sent):
    payload = {"entry": [{"changes": [{"field": "messages", "value": {
        "metadata": {"phone_number_id": PHONE_ID},
        "statuses": [{"id": "wamid.X", "status": "delivered", "recipient_id": CUSTOMER}]}}]}]}
    assert _post(client, payload).status_code == 200
    assert sent == []


def test_unsupported_media_gets_a_polite_text_only_notice(client, sent):
    image = {"from": CUSTOMER, "id": "wamid.IMG", "timestamp": "1", "type": "image", "image": {"id": "m1"}}
    assert _post(client, _payload(image)).status_code == 200
    assert sent == [(PHONE_ID, CUSTOMER, meta_whatsapp.UNSUPPORTED_MESSAGE)]


def test_unknown_phone_number_id_is_dropped_without_reply(client, sent):
    assert _post(client, _payload(_text("wamid.U1"), phone_id="999")).status_code == 200
    assert sent == []


def test_tenant_isolation_between_two_numbers(client, sent, make_business, business_id):
    other = make_business(name="Other Co")
    BusinessService.update_business(other, {"meta_phone_number_id": "222"})
    _post(client, _payload(_text("wamid.T1", "hello"), phone_id="222"))
    with get_session() as session:
        owners = set(session.scalars(select(Conversation.business_id)).all())
    assert owners == {other} and sent[0][0] == "222"


def test_enqueue_failure_returns_500_and_allows_redelivery(client, sent, monkeypatch):
    import app as app_module

    real = app_module.enqueue_meta_message
    monkeypatch.setattr(app_module, "enqueue_meta_message", lambda *a, **k: "inline_error")
    payload = _payload(_text("wamid.RETRY", "book"))
    assert _post(client, payload).status_code == 500 and sent == []

    monkeypatch.setattr(app_module, "enqueue_meta_message", real)
    assert _post(client, payload).status_code == 200 and len(sent) == 1


def test_processed_webhook_id_column_fits_long_wamids():
    assert ProcessedWebhook.provider_message_id.type.length >= 128


# -- background job ----------------------------------------------------------------
def test_send_failure_does_not_raise_or_replay_the_conversation(business_id, monkeypatch):
    from apex_receptionist.services import meta_jobs

    def failing_send(*args, **kwargs):
        raise MetaSendError("HTTP 400")

    monkeypatch.setattr(meta_jobs, "send_text", failing_send)
    handled = []

    class Spy:
        def handle(self, business_id, sender, message):
            handled.append((business_id, sender, message))
            return "reply"

    monkeypatch.setattr(meta_jobs, "_service", Spy())
    outcome = meta_jobs.process_meta_message(business_id, CUSTOMER, "book", PHONE_ID)
    assert outcome == "send_failed" and handled == [(business_id, f"whatsapp:+{CUSTOMER}", "book")]


def test_meta_jobs_are_not_retried_by_rq(monkeypatch):
    from apex_receptionist.services import jobs

    class FakeQueue:
        def __init__(self):
            self.calls = []

        def enqueue(self, func, *args, **kwargs):
            self.calls.append((func, args, kwargs))

    queue = FakeQueue()
    monkeypatch.setattr(jobs, "get_queue", lambda: queue)
    assert jobs.enqueue_meta_message(1, CUSTOMER, "hi", PHONE_ID) == "enqueued"
    func, args, kwargs = queue.calls[0]
    assert func.endswith("meta_jobs.process_meta_message") and kwargs["retry"] is None


# -- adapter units -----------------------------------------------------------------
class _Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body if body is not None else {}

    def json(self):
        return self._body


class _Http:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def test_send_text_builds_the_graph_request():
    http = _Http(_Resp(200, {"messages": [{"id": "wamid.OUT"}]}))
    message_id = send_text(PHONE_ID, f"whatsapp:+{CUSTOMER}", "Hi", api_version="v99.0", http=http, sleep=lambda s: None)
    assert message_id == "wamid.OUT"
    call = http.calls[0]
    assert call["url"] == f"https://graph.facebook.com/v99.0/{PHONE_ID}/messages"
    assert call["headers"]["Authorization"] == "Bearer EAAtest-token"
    assert call["json"] == {"messaging_product": "whatsapp", "to": CUSTOMER, "type": "text",
                            "text": {"body": "Hi", "preview_url": False}}
    assert call["timeout"] == meta_whatsapp.SEND_TIMEOUT_SECONDS


def test_send_text_truncates_to_whatsapp_limit():
    http = _Http(_Resp(200, {"messages": [{"id": "x"}]}))
    send_text(PHONE_ID, CUSTOMER, "a" * 5000, http=http, sleep=lambda s: None)
    assert len(http.calls[0]["json"]["text"]["body"]) == meta_whatsapp.MAX_TEXT_LENGTH


def test_send_text_retries_transient_failures_with_backoff():
    sleeps = []
    http = _Http(_Resp(500), requests.Timeout(), _Resp(200, {"messages": [{"id": "ok"}]}))
    assert send_text(PHONE_ID, CUSTOMER, "Hi", http=http, sleep=sleeps.append) == "ok"
    assert len(http.calls) == 3 and sleeps == [1, 2]


def test_send_text_does_not_retry_permanent_errors_or_leak_the_token():
    http = _Http(_Resp(401, {"error": {"code": 190, "message": "Invalid OAuth access token"}}))
    with pytest.raises(MetaSendError) as exc:
        send_text(PHONE_ID, CUSTOMER, "Hi", http=http, sleep=lambda s: None)
    assert len(http.calls) == 1 and "190" in str(exc.value) and "EAAtest-token" not in str(exc.value)


def test_send_text_gives_up_after_three_attempts():
    http = _Http(_Resp(429), _Resp(503), _Resp(502))
    with pytest.raises(MetaSendError, match="3 attempts"):
        send_text(PHONE_ID, CUSTOMER, "Hi", http=http, sleep=lambda s: None)
    assert len(http.calls) == 3


def test_send_text_requires_an_access_token(monkeypatch):
    monkeypatch.delenv("META_ACCESS_TOKEN")
    with pytest.raises(MetaSendError, match="META_ACCESS_TOKEN"):
        send_text(PHONE_ID, CUSTOMER, "Hi", http=_Http(), sleep=lambda s: None)


def test_parse_inbound_tolerates_garbage_and_collects_every_message():
    assert parse_inbound(None) == [] and parse_inbound([]) == [] and parse_inbound({"entry": [None, {}]}) == []
    payload = _payload(_text("wamid.P1", " hi "), {"from": "", "id": "wamid.P2", "type": "text", "text": {"body": "x"}})
    parsed = parse_inbound(payload)
    assert [(m.message_id, m.text, m.supported) for m in parsed] == [("wamid.P1", "hi", True)]


def test_signature_helper_edge_cases():
    raw = b"{}"
    assert meta_whatsapp.is_valid_signature(raw, _sign(raw), APP_SECRET)
    assert not meta_whatsapp.is_valid_signature(raw, None, APP_SECRET)
    assert not meta_whatsapp.is_valid_signature(raw, _sign(raw)[len("sha256="):], APP_SECRET)
    assert not meta_whatsapp.is_valid_signature(raw, _sign(raw), "")


# -- business configuration --------------------------------------------------------
def test_meta_phone_number_id_validation_and_uniqueness(make_business, business_id):
    other = make_business(name="Other")
    with pytest.raises(ValidationError, match="digits"):
        BusinessService.update_business(other, {"meta_phone_number_id": "12ab"})
    with pytest.raises(ValidationError, match="already assigned"):
        BusinessService.update_business(other, {"meta_phone_number_id": PHONE_ID})
    assert BusinessService.get_by_meta_phone_number_id(PHONE_ID).id == business_id
    assert BusinessService.get_by_meta_phone_number_id("") is None
    BusinessService.update_business(business_id, {"meta_phone_number_id": "  "})
    assert BusinessService.get_by_meta_phone_number_id(PHONE_ID) is None
