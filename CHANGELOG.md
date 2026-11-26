# Changelog

## 0.2.0

### Added
- **Service mode** (`pip install "cognospay-engine[service]"`): an HTTP API with API keys (hashed, merchant-scoped or admin),
  idempotent requests, merchants and payout routes, payment links, and **signed webhooks** from a transactional outbox
  (retries with backoff, dead-letter, per-event lease, SSRF protection). CLI: `cognospay-engine service init-db | create-merchant |
  create-key | serve | worker`. Dockerfile, docker-compose (Postgres + API + worker), `.env.example`, `docs/openapi.json`, `docs/SERVICE.md`.
- **B2C payouts** (`engine.send_b2c`, `retry_b2c`): claim-first, idempotent on a caller-supplied key, ambiguous outcomes never retried.
- **Refunds** (`engine.reverse_payment`): Daraja Transaction Reversal with claim-then-verify against payouts; payments gain `reversing` / `REVERSED`.
- **C2B** (`handle_c2b_validation`, `handle_c2b_confirmation`, `register_c2b_urls`): de-duplicated on `TransID`; not auto-paid-out by default.
- **Configurable merchant id type** (`configure_merchant_id("str")` / `COGNOSPAY_MERCHANT_ID_TYPE`).
- Callback router: B2C, reversal and C2B routes; optional `allowed_ips` (+ `trust_forwarded_for`) and `kinds`.
- New hooks: `on_payment_reversed`, `on_b2c_settled`, `validate_c2b`. `production_problems(..., c2b=True)` flags "mpesa" in C2B URLs.
- New attention reports: `b2c_ambiguous`, `b2c_pending_over_1h`, `reversals_ambiguous`, `reversals_pending_over_1h`, `c2b_unmatched_merchant`.

### Changed
- `disburse()` refuses (and a racing claim cancels) payouts for payments that are not `SUCCESS`.
- `StkRejected` / `StkUnconfirmed` carry `payment_id`.
- Daraja endpoint paths for B2C, reversal and C2B are configurable on `DarajaConfig` (Safaricom versions them).

### Not verified
- C2B, B2C and reversals use Daraja's documented payloads but were **not run against live Daraja**. The Dockerfile and
  compose file were syntax-checked only. The PHP webhook snippet in docs/SERVICE.md was not executed (the Node one is).

## 0.1.0

Initial extraction from CognosPay's payment code (STK push, links, callbacks, B2B payouts, reconciliation).

### Decoupled
- No global settings, no framework: `DarajaConfig`, `EngineSettings`, `PaymentEngine(gateway, payout_resolver, hooks)`.
- Raw SQL against `merchants`/`invoices`/`students` replaced by `payout_resolver` and hooks; school-fee and
  invoice side-effects, Redis checks, platform billing and data-rights jobs are no longer part of the engine.
- Raw `text()` SQL ported to SQLAlchemy 2.0; guarded-UPDATE and claim-first semantics preserved and covered by tests.
- Optional collect-only mode (no `payout_resolver` = no B2B).

### Behaviour changes vs CognosPay (review each)
- `AccountReference` is truncated to 12 chars and `TransactionDesc` to 13 (documented Daraja limits). Previously unbounded.
- The browser-style `User-Agent` header is sent on every Daraja call (previously STK push only).
- Phone numbers are masked in all log lines; malformed callback bodies are no longer logged in full.
- A throttled request (429) now rolls back its transaction, releasing the Postgres advisory lock immediately.
- All FAILED transitions go through one guarded `mark_failed()` and fire the new `on_payment_failed` hook.
  Synchronous STK rejections still raise to the caller and do **not** fire it.
- `payments.token` and `payments.transaction_id` (unused) are not mapped; `merchant_id` has no FK.
- `ix_payments_checkout_request_id` and `ix_payments_link_id` are declared (existing databases: add via migration).
- `finalize_successful_payment(engine, session, payment_id, receipt)` loads the payment itself (was passed merchant/amount/link).

### Added
- `examples/flet_dashboard`: interactive Flet 0.86 "Engine Lab" (12 scenarios, live pipeline, tables, scriptable fake Safaricom); `demo` extra.
- `FakeGateway`, `stk_callback_body`, `b2b_result_body` test helpers; FastAPI adapter; `cognospay-engine` CLI;
  `production_problems()` startup check; `DarajaConfig.stk_transaction_type` / `party_b` (default unchanged; untested against live Daraja).
