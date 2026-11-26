# Security

This library moves money. Please report vulnerabilities privately (GitHub "Report a vulnerability" on this
repository, or the security contact you publish) and do not open a public issue for them.

## Hardening checklist for integrators

- Callback URL secret: 24+ random characters, https only, rotate if a log ever leaks it. Call
  `install_callback_redaction()` so access logs never print it.
- Never take `merchant_id` from request input; derive it from your authentication.
- Never return a `CheckoutRequestID` or raw Safaricom payloads to an anonymous client.
- Treat `payments.phone` and `mpesa_callbacks.payload` as personal data (encryption at rest, retention).
- Optionally restrict the callback routes to Safaricom's published source IPs at your proxy; the engine does not.
- Don't commit `.env` files; `MPESA_SECURITY_CREDENTIAL` and the passkey are as sensitive as a password.
- Never retry an *ambiguous* payout (`initiating`, `api_error`, `queue_timeout`) without checking the Safaricom portal.

## Service mode

- Admin keys can create merchants, change payout destinations and send B2C. Keep them out of application code
  paths that serve end users; use merchant keys there.
- B2C is admin-only by default because the service has no per-merchant balances (see docs/SERVICE.md).
- Webhook URLs are validated against SSRF at registration and before each delivery, and redirects are not followed.
  Still run the worker in a network that cannot reach internal services.
- Terminate TLS in front of the API and rate-limit per key/IP there.
- C2B confirmations cannot be verified with Safaricom: restrict the callback routes to Safaricom's source IPs
  (`SERVICE_CALLBACK_ALLOWED_IPS`) before enabling `c2b_auto_payout`.
