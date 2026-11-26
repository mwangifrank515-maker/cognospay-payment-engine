"""Wires the engine to the service's tables: merchants (payout routes), webhook hooks, maintenance."""
import logging
import re
import uuid
from datetime import timedelta

from sqlalchemy import delete, select

from ..config import DarajaConfig
from ..daraja import DarajaClient
from ..engine import Hooks, PaymentEngine, PayoutRoute
from .models import IdempotencyRecord, Merchant
from .serializers import b2c_json, payment_json
from .webhooks import backfill_recent, emit

logger = logging.getLogger("cognospay_engine.service")


def merchant_resolver(session, merchant_id):
    m = session.get(Merchant, merchant_id)
    if m is None or not m.active or not m.payout_type or not m.payout_number:
        return None                  # recorded as 'no_destination_configured' and retried once configured
    return PayoutRoute(m.payout_type, m.payout_number, m.fee_fraction)


def c2b_merchant_resolver(session, shortcode, bill_ref):
    """The customer's account number must START with the merchant id, e.g. ``12`` or ``12-INV-9``."""
    m = re.match(r"^(\d{1,9})(?:[^0-9].*)?$", str(bill_ref or "").strip())
    if not m:
        return None
    merchant = session.get(Merchant, int(m.group(1)))
    return merchant.id if merchant and merchant.active else None


def build_engine(settings, session_factory, gateway=None) -> PaymentEngine:
    gateway = gateway or DarajaClient(DarajaConfig.from_env())

    def alert(subject, message):
        logger.warning("ALERT: %s: %s", subject, message)
        try:
            with session_factory() as s:       # alerts go to ADMIN endpoints only (merchant_id=None)
                emit(s, "alert.raised", uuid.uuid4().hex, {"subject": subject, "message": message}, None)
        except Exception:
            logger.exception("could not queue alert webhook")

    def purge_idempotency(session, now):
        session.execute(delete(IdempotencyRecord).where(IdempotencyRecord.created_at < now - timedelta(hours=48)))
        session.commit()

    hooks = Hooks(
        alert=alert,
        on_payment_succeeded=lambda s, p: emit(s, "payment.succeeded", p.id, payment_json(p), p.merchant_id),
        on_payment_failed=lambda s, p: emit(s, "payment.failed", p.id, payment_json(p), p.merchant_id),
        on_payment_reversed=lambda s, p: emit(s, "payment.reversed", p.id, payment_json(p), p.merchant_id),
        on_b2c_settled=lambda s, b: emit(s, "b2c.sent" if b.status == "sent" else "b2c.failed", b.id, b2c_json(b), b.merchant_id),
        maintenance=[lambda s, now: backfill_recent(s, now), purge_idempotency],
    )
    eng = PaymentEngine(gateway, hooks=hooks, payout_resolver=merchant_resolver if settings.payouts else None,
                        c2b_merchant_resolver=c2b_merchant_resolver if settings.c2b else None)
    return eng


__all__ = ["build_engine", "merchant_resolver", "c2b_merchant_resolver", "select"]
