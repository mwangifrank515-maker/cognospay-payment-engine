# Service mode: use the engine from any language

Run the engine as an HTTP service. Your PHP, Node, Laravel, Java, Go or mobile backend talks to it with plain
JSON over HTTPS and receives **signed webhooks** when money moves. The machine-readable contract is
[`docs/openapi.json`](openapi.json) (generate a typed client with any OpenAPI generator); a running service also
serves interactive docs at `/docs`.

```
your backend ──POST /v1/payments (API key, Idempotency-Key)──▶ service ──STK push──▶ customer
      ▲                                                          │  ▲
      └────────── signed webhook: payment.succeeded ◀── worker ◀─┘  └── Safaricom callbacks
```

## Library or service?

| | Library | Service |
|---|---|---|
| Language | Python only | Any |
| You write | callbacks, hooks, reconciler wiring | HTTP calls + one webhook endpoint |
| Merchants / payout destinations | your own tables | built in (`/v1/merchants`) |
| Auth, idempotency, webhooks | yours | built in |
| Best for | a Python app that wants full control | everyone else, or several systems sharing one payments core |

## Quickstart (Docker)

```bash
cp .env.example .env            # set POSTGRES_PASSWORD, your MPESA_* values, MPESA_CALLBACK_SECRET
docker compose up --build -d    # postgres + api + worker

# bootstrap: an ADMIN key, a merchant, and that merchant's own key (each key is printed ONCE)
docker compose run --rm api cognospay-engine service create-key --name backoffice --admin
docker compose run --rm api cognospay-engine service create-merchant --name "Acme Ltd" --till 555111 --fee 0.02
docker compose run --rm api cognospay-engine service create-key --name acme-shop --merchant-id 1
```

Without Docker: `pip install "cognospay-engine[service]"`, set the same variables, then
`cognospay-engine service init-db`, `... service serve` and `... service worker` (the worker is **not optional**:
it runs the reconciler and delivers webhooks).

Put a TLS-terminating reverse proxy in front of the API. Safaricom needs a public `https` callback URL
(`MPESA_CALLBACK_BASE_URL`), and API keys must never travel over plain http.

## Authentication

`Authorization: Bearer cpk_...` (or `X-API-Key`). Keys are stored as a SHA-256 hash and shown once.

| Key | Can |
|---|---|
| **Merchant key** | create/read **its own** payments, links, webhooks, reversals. Never sees another merchant (a foreign id is a `404`). |
| **Admin key** | everything above for any merchant (pass `merchant_id`), plus merchants, API keys, B2C payouts, C2B registration |

## A payment, end to end

```bash
curl -X POST $API/v1/payments \
  -H "Authorization: Bearer $KEY" -H "Idempotency-Key: order-1042" -H "Content-Type: application/json" \
  -d '{"phone":"0712345678","amount":1500,"reference":"order-1042"}'
# 201 {"id":17,"status":"pending","amount":1500,"phone":"25471***78","reference":"order-1042",...}
```
The customer gets the M-Pesa prompt. When they pay, Safaricom calls the service, which **verifies the payment with
Safaricom and checks the amount**, marks it `SUCCESS`, pays the merchant (if payouts are on) and queues a
`payment.succeeded` webhook to your server. Poll `GET /v1/payments/17` if you prefer, but **never** treat anything
the customer's browser says as proof of payment.

| Endpoint | Purpose |
|---|---|
| `POST /v1/payments` | STK push (`merchant_id` only for admin keys) |
| `GET /v1/payments/{id}` · `GET /v1/payments?reference=&status=&before_id=&limit=` | read / search |
| `POST /v1/payments/{id}/reverse` | refund (see below) |
| `POST /v1/links` · `GET /v1/public/links/{id}` · `POST /v1/public/links/{id}/pay` | shareable payment links; the last two need no key (a hosted checkout page calls them; throttled per phone) |
| `POST /v1/payouts` · `GET /v1/payouts/{id}` · `POST /v1/payouts/{id}/retry` | B2C: send money to a customer's phone (**admin**) |
| `POST /v1/webhook-endpoints` · `GET` · `DELETE /{id}` · `GET /v1/webhook-events` · `POST /v1/webhook-events/{id}/retry` | webhooks and their delivery log |
| `POST /v1/merchants` · `GET/PATCH /v1/merchants/{id}` · `POST /v1/api-keys` · `DELETE /v1/api-keys/{id}` | admin |
| `POST /v1/admin/c2b/register-urls` | register C2B URLs with Safaricom (`SERVICE_C2B=1`) |
| `GET /healthz` · `GET /readyz` | liveness · readiness (checks the database) |

Statuses: payments `pending → SUCCESS | FAILED | unconfirmed → reversing → REVERSED`; payouts and reversals
`initiating → pending → sent | failed`. A payment can legitimately move **FAILED → SUCCESS** (a late callback that
Safaricom confirms), so treat the newest state as truth.

Errors are always `{"detail": "..."}`: `400` bad phone, `401` bad key, `403` wrong scope, `404` unknown or not yours,
`409` conflict, `410` link used/expired, `422` validation, `429` too many pushes to one phone, `502` Safaricom
rejected, `503` outcome unknown (see below).

### Idempotency (read this once)

Send an `Idempotency-Key` header on `POST /v1/payments` (B2C takes `idempotency_key`). The same key with the same
body returns the **original response** (`Idempotent-Replayed: true`) and never pushes twice; the same key with a
different body is `422`/`409`.

The important case is **`503`**: the push *may* have reached the customer's phone. The response carries the
`payment_id`; the key is kept, so retrying with it returns that same `503` instead of sending a second prompt.
Wait for the webhook (or poll the payment) rather than retrying. Network timeouts on *your* side are safe to
retry with the same key.

## Webhooks

Register an HTTPS endpoint (the signing secret is shown once):

```bash
curl -X POST $API/v1/webhook-endpoints -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"url":"https://shop.example.com/hooks/payments","events":["payment.succeeded","payment.failed"]}'
```

| Event | When |
|---|---|
| `payment.succeeded` | verified and credited |
| `payment.failed` | cancelled, rejected, or flagged (wrong amount...) |
| `payment.reversed` | a refund completed |
| `b2c.sent` / `b2c.failed` | a B2C payout reached a final state |
| `alert.raised` | something needs a human (**admin endpoints only**) |

Body: `{"id":"evt_...","type":"payment.succeeded","created":"...Z","data":{ ...the payment... }}`. Phone numbers are
masked. Headers: `Cognos-Signature: t=<unix>,v1=<hex>`, `Cognos-Event-Id`, `Cognos-Event-Type`.

**Always verify the signature over the RAW request body** (not re-serialised JSON): `v1 = HMAC-SHA256(secret,
"<t>." + rawBody)`, and reject timestamps older than ~5 minutes.

Node (this exact snippet is executed by the test suite):
```js
const crypto = require('crypto');
function verify(secret, header, rawBody, toleranceSec = 300) {
  const parts = Object.fromEntries(header.split(',').map(p => p.split('=')));
  if (!parts.t || !parts.v1) return false;
  if (Math.abs(Date.now() / 1000 - Number(parts.t)) > toleranceSec) return false;
  const expected = crypto.createHmac('sha256', secret).update(parts.t + '.').update(rawBody).digest('hex');
  const a = Buffer.from(expected), b = Buffer.from(parts.v1);
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}
// Express: use express.raw({type: 'application/json'}) so req.body is the untouched Buffer.
```
PHP / Laravel (**not executed here: review before use**):
```php
function verifySignature(string $secret, string $header, string $rawBody, int $tolerance = 300): bool {
    parse_str(str_replace(',', '&', $header), $p);                 // "t=...,v1=..." -> ['t'=>..., 'v1'=>...]
    if (!isset($p['t'], $p['v1']) || abs(time() - (int)$p['t']) > $tolerance) return false;
    return hash_equals(hash_hmac('sha256', $p['t'] . '.' . $rawBody, $secret), $p['v1']);
}
// Laravel controller: verifySignature($secret, $request->header('Cognos-Signature'), $request->getContent())
```
Python: `cognospay_engine.service.security.verify_signature(secret, header, raw_body)`.

**Delivery semantics.** At least once: your handler must be idempotent on the event `id`. Respond `2xx` quickly
(do the work after). Anything else is retried with backoff (1 min, 5 min, 30 min, 2 h, 6 h, 12 h, 24 h) and then
parked as `dead`; look at `GET /v1/webhook-events?status=dead` and re-queue with `POST .../retry`. Ordering is not
guaranteed. Events are written to an **outbox in the same database**, and the worker re-emits anything a crash
may have skipped, so a payment that succeeded is never silently missing its webhook.

**URL safety.** The service refuses webhook URLs that are not `https` or that resolve to private, loopback or
link-local addresses (e.g. cloud metadata), at registration **and** before every delivery, and it never follows
redirects. Run the worker where it cannot reach your internal network anyway: a DNS-rebinding attacker can still
race the check.

## Refunds (`POST /v1/payments/{id}/reverse`)

Reverses the customer's payment via Daraja. The engine refuses (`409`) when the money has already left for the
merchant (payout pending/sent): arrange a clawback instead. While a refund is in flight the payment is
`reversing` and cannot be paid out. If Safaricom times out, it stays `reversing` and `alert.raised` fires: check the
portal before doing anything else. Needs `MPESA_INITIATOR_NAME` / `MPESA_SECURITY_CREDENTIAL`.

## B2C payouts: why they are admin-only

`POST /v1/payouts` sends money from **your** shortcode to any phone. The service does **not** keep per-merchant
balances or a ledger, so a merchant key allowed to call it could drain your shared float to any number. It is
therefore admin-only by default. `SERVICE_MERCHANT_B2C=1` lifts that: enable it only if *your own* backend
enforces each merchant's available balance before calling the service.

## C2B (customers paying your paybill/till)

`SERVICE_C2B=1`, then `POST /v1/admin/c2b/register-urls` once per environment. The customer's **account number
must start with the merchant id** (`12` or `12-INV-9`). Each payment is recorded `SUCCESS` and emits
`payment.succeeded`, but **it is never paid out automatically**: Safaricom offers no way to verify a C2B
confirmation, so the secret in the URL is the only authentication. Restrict the callback routes with
`SERVICE_CALLBACK_ALLOWED_IPS` and keep the word "mpesa"/"safaricom" out of your callback domain (Daraja rejects
such URLs at registration).

## Configuration

| Variable | Default | |
|---|---|---|
| `DATABASE_URL` | sqlite file | use PostgreSQL in production (`postgresql+psycopg2://...`) |
| `MPESA_*` | | see `.env.example` |
| `SERVICE_PAYOUTS` | `1` | `0` = collect-only (no initiator credentials needed) |
| `SERVICE_C2B` | `0` | |
| `SERVICE_MERCHANT_B2C` | `0` | see above |
| `SERVICE_CALLBACK_ALLOWED_IPS` | none | comma-separated; applies to every Safaricom callback route |
| `SERVICE_TRUST_FORWARDED_FOR` | `0` | `1` only if your proxy **overwrites** `X-Forwarded-For` |
| `SERVICE_WORKER_INTERVAL` | `30` | seconds between worker passes |
| `SERVICE_ALLOW_INSECURE_WEBHOOKS` / `SERVICE_ALLOW_PRIVATE_WEBHOOKS` | `0` | **development only** |

## Operating it

- Run **at least one worker**. Watch `GET /readyz`, and register an admin webhook for `alert.raised`.
- Back up the database: it is the ledger. Apply schema changes with Alembic in production (`init-db` only creates missing tables).
- Rate-limit at the reverse proxy; the service throttles per phone number but not per API key or IP.
- Rotate a leaked key: create a new one, switch over, `DELETE /v1/api-keys/{id}` the old one.

## Limits (be honest with yourself)

No per-merchant ledger or balances, no settlements/reporting UI, KES only, no rate limiting, no admin dashboard.
Tested against a fake Safaricom (including a real-HTTP mock); **not** against live Daraja: run the sandbox flow before
real money. The Dockerfile and compose file were validated for syntax only (no Docker in the build environment).
