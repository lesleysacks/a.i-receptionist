# Meta WhatsApp Cloud API channel

Apex can receive and answer WhatsApp messages directly through Meta's Cloud API,
alongside the existing Twilio channel. Both feed the same `ConversationService`
(booking state machine, intelligence pipeline, AI fallback), so behaviour is identical.

```
Customer -> Meta -> POST /webhooks/meta
                      verify X-Hub-Signature-256 (raw body)
                      claim wamid in processed_webhooks   (dedupe)
                      resolve tenant by metadata.phone_number_id
                      enqueue process_meta_message        (RQ; inline without Redis)
                    <- 200 immediately
Worker: ConversationService.handle() -> Graph API POST /{phone_number_id}/messages
```

## Environment

| Variable | Purpose |
|---|---|
| `META_VERIFY_TOKEN` | Random string you also type into Meta's webhook config (GET handshake). |
| `META_APP_SECRET` | App secret (App settings > Basic). Every POST is rejected without a valid signature. |
| `META_ACCESS_TOKEN` | **Long-lived System User token** with `whatsapp_business_messaging`. The temporary token from API Setup expires within hours. |
| `META_GRAPH_API_VERSION` | Defaults to `v23.0`. Check Meta's supported versions; old ones are retired. |

Meta variables are optional: a Twilio-only deployment needs none of them. Without
`META_APP_SECRET` / `META_VERIFY_TOKEN` the endpoint refuses every request (fails closed).

## Setup

1. Meta for Developers: create a Business app, add the **WhatsApp** product.
2. Note the **Phone number ID** (API Setup). This is *not* the phone number.
3. Run the migration (`alembic upgrade head`) and assign the id to a business:
   `PUT /admin/business` with `{"meta_phone_number_id": "<id>"}` (digits only, unique per business).
4. Set the env vars above and restart the web app and the worker.
5. WhatsApp > Configuration: Callback URL `https://<public-host>/webhooks/meta`, your verify token,
   then subscribe to the **messages** field.
6. Message the test number. Run a worker (`python worker.py`, needs `REDIS_URL`) in production.

## Behaviour worth knowing

- **Customers are one identity across channels.** A Meta sender `27831234567` is stored as
  `whatsapp:+27831234567`, the same form Twilio uses.
- **Duplicates:** Meta delivers at least once. The message id is claimed before enqueueing, so a retry
  cannot double-reply. If enqueueing itself fails the claim is released and we return 500 so Meta redelivers.
- **Send failures are not replayed.** Handling a message advances the booking state, so the job is never
  re-queued by RQ. Sending retries transient errors (timeout, 429, 5xx) three times with backoff; permanent
  errors (4xx) fail immediately and are logged. The customer simply gets no reply and can write again.
- **Without Redis** the job runs inline inside the webhook request. That is fine for local development, but
  a slow AI call can make Meta time out and retry, so run Redis + a worker in production.
- Non-text messages (images, voice notes) get a polite "text only" reply.

## Known limitations

- **24-hour window.** Free-form replies work only within 24h of the customer's last message. Reminders and
  owner notifications still go out via Twilio (`services/notifications.py`); sending them over Meta needs
  approved message templates and is not implemented. A Meta-only deployment will not deliver reminders yet.
- **One access token for all tenants.** Fine while every number sits in one Meta business portfolio. A
  per-tenant token would need encrypted storage and is deliberately not stored in plaintext in the database.
- Production use beyond the test number requires Meta business verification and a registered number.
