"""Outbound webhooks via a transactional outbox.

An event is a ROW (unique per endpoint + type + object) written by the engine's hooks, then
delivered by the worker with signed requests, exponential backoff and a dead-letter state. Because
the row is unique, the worker can re-emit anything a crash may have skipped (``backfill_recent``),
so a payment that succeeded is never silently missing its webhook.

Delivery is AT LEAST ONCE: receivers must be idempotent on the event ``id``. Events for one object
can arrive out of order, and a payment can move FAILED -> SUCCESS (a late callback), so treat the
payload as a hint and fetch the object (or trust the newest event) before acting.
"""
import json
import logging
import uuid
from datetime import timedelta

import requests
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from ..clock import utcnow
from ..models import B2CPayout, Payment, PaymentStatus
from .models import WebhookEndpoint, WebhookEvent
from .security import signature_header, validate_webhook_url
from .serializers import b2c_json, iso, payment_json

logger = logging.getLogger("cognospay_engine.service.webhooks")

EVENT_TYPES = ("payment.succeeded", "payment.failed", "payment.reversed", "b2c.sent", "b2c.failed", "alert.raised")
BACKOFF_SECONDS = (60, 300, 1800, 7200, 21600, 43200, 86400)      # then dead after MAX_ATTEMPTS
MAX_ATTEMPTS = 8
LEASE = timedelta(minutes=5)


def _matches(endpoint: WebhookEndpoint, event_type: str) -> bool:
    return endpoint.events == "*" or event_type in endpoint.events.split(",")


def emit(session, event_type: str, object_id, data: dict, merchant_id) -> int:
    """Queue ``event_type`` for every matching endpoint. Idempotent per (endpoint, type, object)."""
    q = select(WebhookEndpoint).where(WebhookEndpoint.active.is_(True))
    q = q.where(or_(WebhookEndpoint.merchant_id.is_(None), WebhookEndpoint.merchant_id == merchant_id)
                if merchant_id is not None else WebhookEndpoint.merchant_id.is_(None))
    created = 0
    for ep in session.execute(q).scalars().all():
        if not _matches(ep, event_type):
            continue
        exists = session.execute(select(WebhookEvent.id).where(
            WebhookEvent.endpoint_id == ep.id, WebhookEvent.event_type == event_type,
            WebhookEvent.object_id == str(object_id))).first()
        if exists:
            continue
        public_id = "evt_" + uuid.uuid4().hex[:24]
        payload = json.dumps({"id": public_id, "type": event_type, "created": iso(utcnow()), "data": data},
                             separators=(",", ":"), default=str)
        try:
            session.add(WebhookEvent(public_id=public_id, endpoint_id=ep.id, event_type=event_type,
                                     object_id=str(object_id), payload=payload, status="pending",
                                     next_attempt_at=utcnow(), created_at=utcnow()))
            session.commit()
            created += 1
        except IntegrityError:            # a concurrent emitter won: that is fine
            session.rollback()
    return created


def _fail(session, ev: WebhookEvent, error: str, now) -> str:
    attempts = ev.attempts + 1
    dead = attempts >= MAX_ATTEMPTS
    session.execute(update(WebhookEvent).where(WebhookEvent.id == ev.id).values(
        attempts=attempts, last_error=error[:500], status="dead" if dead else "pending",
        next_attempt_at=None if dead else now + timedelta(seconds=BACKOFF_SECONDS[min(attempts - 1, len(BACKOFF_SECONDS) - 1)])))
    session.commit()
    return "dead" if dead else "retried"


def deliver_due(session, *, settings, now=None, http=None, limit: int = 50) -> dict:
    """Send every due event. Safe to run from several workers: a lease makes one worker own an event."""
    now, http = now or utcnow(), http or requests
    out = {"delivered": 0, "retried": 0, "dead": 0}
    due = select(WebhookEvent.id).where(WebhookEvent.status == "pending",
                                        or_(WebhookEvent.next_attempt_at.is_(None), WebhookEvent.next_attempt_at <= now))
    for ev_id in session.execute(due.order_by(WebhookEvent.id).limit(limit)).scalars().all():
        won = session.execute(update(WebhookEvent).where(
            WebhookEvent.id == ev_id, WebhookEvent.status == "pending",
            or_(WebhookEvent.next_attempt_at.is_(None), WebhookEvent.next_attempt_at <= now))
            .values(next_attempt_at=now + LEASE)).rowcount
        session.commit()
        if not won:
            continue
        ev = session.get(WebhookEvent, ev_id, populate_existing=True)
        ep = session.get(WebhookEndpoint, ev.endpoint_id, populate_existing=True)
        if ep is None or not ep.active:
            session.execute(update(WebhookEvent).where(WebhookEvent.id == ev_id).values(
                status="dead", last_error="endpoint_inactive", next_attempt_at=None))
            session.commit()
            out["dead"] += 1
            continue
        try:
            validate_webhook_url(ep.url, allow_insecure=settings.allow_insecure_webhooks,
                                 allow_private=settings.allow_private_webhooks)
            body = ev.payload.encode()
            resp = http.post(ep.url, data=body, timeout=settings.webhook_timeout, allow_redirects=False, headers={
                "Content-Type": "application/json", "User-Agent": "cognospay-webhooks/0.2",
                "Cognos-Event-Id": ev.public_id, "Cognos-Event-Type": ev.event_type,
                "Cognos-Signature": signature_header(ep.secret, body)})
            ok, error = 200 <= resp.status_code < 300, f"HTTP {resp.status_code}"
        except ValueError as e:
            ok, error = False, f"blocked: {e}"
        except Exception as e:                       # network error, timeout...
            ok, error = False, f"{type(e).__name__}"
        if ok:
            session.execute(update(WebhookEvent).where(WebhookEvent.id == ev_id).values(
                status="delivered", attempts=ev.attempts + 1, delivered_at=utcnow(), last_error=None, next_attempt_at=None))
            session.commit()
            out["delivered"] += 1
        else:
            out[_fail(session, ev, error, now)] += 1
    return out


def backfill_recent(session, now=None, hours: int = 48, limit: int = 500) -> int:
    """Re-emit events for recent objects. A crash between "payment committed" and "event queued" would
    otherwise lose the webhook; emit() is idempotent, so this only fills real gaps."""
    now = now or utcnow()
    since, n = now - timedelta(hours=hours), 0
    for status, etype in ((PaymentStatus.SUCCESS, "payment.succeeded"), (PaymentStatus.FAILED, "payment.failed"),
                          (PaymentStatus.REVERSED, "payment.reversed")):
        for p in session.execute(select(Payment).where(Payment.status == status, Payment.created_at > since)
                                 .order_by(Payment.id.desc()).limit(limit)).scalars().all():
            n += emit(session, etype, p.id, payment_json(p), p.merchant_id)
    for status, etype in (("sent", "b2c.sent"), ("failed", "b2c.failed")):
        for b in session.execute(select(B2CPayout).where(B2CPayout.status == status, B2CPayout.created_at > since)
                                 .order_by(B2CPayout.id.desc()).limit(limit)).scalars().all():
            n += emit(session, etype, b.id, b2c_json(b), b.merchant_id)
    return n
