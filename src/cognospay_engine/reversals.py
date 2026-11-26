"""Refunds: reverse a collected customer payment (Daraja Transaction Reversal).

Money-safety rules:

* One reversal per payment (``reversals.payment_id`` UNIQUE) and the payment is moved
  ``SUCCESS -> reversing`` with a guarded UPDATE first, which blocks any new payout for it.
* A payment whose merchant payout is in flight or already sent cannot be reversed: that money
  has left your shortcode and needs a clawback you arrange yourself.
* A payout that had FAILED (known not to have moved money) is parked as ``cancelled`` for the
  duration, and restored if the reversal definitely fails.
* Ambiguous answers (timeout) leave the payment ``reversing`` and alert a human: the refund may
  still happen. Only a definite failure puts the payment back to ``SUCCESS``.
"""
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from .callbacks import _fetch as _fetch_payment
from .callbacks import _transition
from .clock import utcnow
from .constants import AMBIGUOUS_DESCS
from .errors import PaymentNotFound, ReversalNotAllowed
from .inbox import parse_result, record_callback, set_outcome
from .models import Disbursement, MpesaCallback, Payment, PaymentStatus, Reversal

logger = logging.getLogger("cognospay_engine.reversals")
_IN_FLIGHT = ("initiating", "pending", "sent")


@dataclass(frozen=True)
class ReversalStarted:
    reversal_id: int
    status: str            # initiating | pending | sent | failed
    result_desc: str | None
    created: bool


def _rev(session, reversal_id):
    return session.execute(select(Reversal).where(Reversal.id == reversal_id)
                           .execution_options(populate_existing=True)).scalar_one_or_none()


def _disb(session, payment_id):
    return session.execute(select(Disbursement).where(Disbursement.payment_id == payment_id)
                           .execution_options(populate_existing=True)).scalar_one_or_none()


def _restore(session, reversal: Reversal) -> None:
    """The reversal DEFINITELY did not happen: put the payment (and any parked payout) back."""
    _transition(session, reversal.payment_id, PaymentStatus.REVERSING, status=PaymentStatus.SUCCESS)
    if reversal.cancelled_disbursement_id:
        session.execute(update(Disbursement).where(
            Disbursement.id == reversal.cancelled_disbursement_id, Disbursement.status == "cancelled")
            .values(status="failed", result_desc="reversal_failed_restored"))
        session.commit()


def _dispatch(eng, session, reversal_id: int) -> Reversal:
    row = _rev(session, reversal_id)
    try:
        result = eng.gateway.reverse(row.transaction_id, int(row.amount), row.remarks or "Refund", "")
    except Exception:
        logger.exception("reversal call raised for reversal_id=%s", reversal_id)
        result = None

    accepted = bool(result) and str(result.get("ResponseCode")) == "0"
    desc = ((result.get("ResponseDescription") or result.get("errorMessage") or "rejected") if result else "api_error")
    conv = (result or {}).get("ConversationID")
    orig = (result or {}).get("OriginatorConversationID") or row.originator_conversation_id
    # Guarded: a result callback may already have settled this row while the call was in flight.
    mine = session.execute(update(Reversal).where(Reversal.id == reversal_id, Reversal.status == "initiating").values(
        status="pending" if accepted else "failed", result_desc=desc)).rowcount
    session.execute(update(Reversal).where(Reversal.id == reversal_id).values(
        conversation_id=conv, originator_conversation_id=orig))
    session.commit()
    row = _rev(session, reversal_id)
    if not mine:
        return row          # the result arrived first and was already applied

    if accepted:
        try:
            replay_reversal_inbox(eng, session, [i for i in (conv, orig) if i])
        except Exception:
            session.rollback()
            logger.exception("reversal inbox replay failed for reversal_id=%s", reversal_id)
    elif desc == "api_error":
        eng.alert(f"Reversal #{reversal_id} outcome unknown",
                  f"payment_id={row.payment_id}: Safaricom did not answer. The refund MAY still happen, so the payment "
                  "stays 'reversing'. Check the portal; it will not be retried automatically.")
    else:
        _restore(session, row)          # explicit rejection: nothing happened
    return _rev(session, reversal_id)


def reverse_payment(eng, session, payment_id: int, *, remarks: str = "Refund") -> ReversalStarted:
    """Refund a SUCCESS payment in full. Idempotent: asking again returns the existing reversal."""
    p = _fetch_payment(session, payment_id)
    if p is None:
        raise PaymentNotFound()

    existing = session.execute(select(Reversal).where(Reversal.payment_id == payment_id)
                               .execution_options(populate_existing=True)).scalar_one_or_none()
    retry_id = None
    if existing is not None:
        if (existing.status == "failed" and (existing.result_desc or "") not in AMBIGUOUS_DESCS
                and p.status == PaymentStatus.SUCCESS):
            retry_id = existing.id          # a definite earlier failure: allow a fresh attempt
        else:
            return ReversalStarted(existing.id, existing.status, existing.result_desc, False)

    if p.status != PaymentStatus.SUCCESS:
        raise ReversalNotAllowed(f"Only SUCCESS payments can be reversed (this one is {p.status})")
    if not p.mpesa_receipt:
        raise ReversalNotAllowed("The M-Pesa receipt for this payment isn't known yet (it was settled by the "
                                 "reconciler). Wait for the callback to fill it in, then try again.")
    d = _disb(session, payment_id)
    if d is not None and d.status in _IN_FLIGHT:
        raise ReversalNotAllowed("The merchant payout for this payment is already in flight or sent. That money "
                                 "has left your shortcode: arrange a clawback instead of a reversal.")

    # CLAIM 1: stop everything else from paying this payment out.
    if not _transition(session, payment_id, PaymentStatus.SUCCESS, status=PaymentStatus.REVERSING):
        raise ReversalNotAllowed("This payment changed while the reversal was starting. Try again.")

    # Park a failed payout so the reconciler can't resend it while we refund.
    cancelled_id = None
    if d is not None and d.status == "failed":
        parked = session.execute(update(Disbursement).where(Disbursement.id == d.id, Disbursement.status == "failed")
                                 .values(status="cancelled", result_desc="payment_reversed"))
        session.commit()
        cancelled_id = d.id if parked.rowcount else None

    # CLAIM 2: the reversal row (UNIQUE payment_id) decides who may call Safaricom.
    try:
        if retry_id is not None:
            won = session.execute(update(Reversal).where(Reversal.id == retry_id, Reversal.status == "failed").values(
                status="initiating", result_desc="initiating", conversation_id=None, remarks=remarks,
                originator_conversation_id=str(uuid.uuid4()), cancelled_disbursement_id=cancelled_id))
            session.commit()
            if won.rowcount == 0:
                raise IntegrityError("retry lost", None, None)
            reversal_id = retry_id
        else:
            row = Reversal(payment_id=payment_id, merchant_id=p.merchant_id, transaction_id=p.mpesa_receipt,
                           amount=float(p.amount), remarks=remarks, status="initiating", result_desc="initiating",
                           originator_conversation_id=str(uuid.uuid4()), cancelled_disbursement_id=cancelled_id,
                           created_at=utcnow())
            session.add(row)
            session.commit()
            reversal_id = row.id
    except IntegrityError:
        session.rollback()
        raise ReversalNotAllowed("A reversal for this payment already exists") from None

    # Re-check: a payout may have been claimed between our first look and CLAIM 1.
    d2 = _disb(session, payment_id)
    if d2 is not None and d2.status in _IN_FLIGHT:
        session.execute(update(Reversal).where(Reversal.id == reversal_id).values(
            status="failed", result_desc="aborted_payout_in_flight"))
        session.commit()
        _restore(session, _rev(session, reversal_id))
        raise ReversalNotAllowed("A merchant payout started at the same moment. The reversal was cancelled.")

    out = _dispatch(eng, session, reversal_id)
    return ReversalStarted(out.id, out.status, out.result_desc, True)


# ── results ──────────────────────────────────────────────────────────────────
def _match(ids):
    return or_(Reversal.conversation_id.in_(ids), Reversal.originator_conversation_id.in_(ids))


def _apply(eng, session, kind: str, body) -> str:
    conv, orig, status, _receipt, desc, _ = parse_result(body)
    ids = [i for i in (conv, orig) if i]
    if not ids:
        return "orphan"
    timeout = kind == "reversal_timeout"
    res = session.execute(update(Reversal).where(_match(ids), Reversal.status.in_(("initiating", "pending"))).values(
        status="failed" if timeout else status, result_desc="queue_timeout" if timeout else desc))
    session.commit()
    if not res.rowcount:
        exists = session.execute(select(Reversal.id).where(_match(ids)).limit(1)).first() is not None
        return "duplicate" if exists else "unmatched"

    row = session.execute(select(Reversal).where(_match(ids)).execution_options(populate_existing=True)).scalars().first()
    if timeout:
        eng.alert(f"Reversal #{row.id} timed out in Safaricom's queue",
                  f"payment_id={row.payment_id} stays 'reversing': the refund may still happen. Check the portal.")
    elif status == "sent":
        if _transition(session, row.payment_id, PaymentStatus.REVERSING, status=PaymentStatus.REVERSED):
            eng.fire(session, "on_payment_reversed", _fetch_payment(session, row.payment_id))
    else:
        _restore(session, row)          # Safaricom says it failed: the payment is back to SUCCESS
        eng.alert(f"Reversal #{row.id} failed: {desc}", f"payment_id={row.payment_id} is SUCCESS again.")
    return "applied"


def process_reversal_callback(eng, session, body, kind: str = "reversal") -> None:
    try:
        conv, orig, _, _, _, code = parse_result(body)
        cb_id = record_callback(session, kind, orig or conv, code, body)
        outcome = _apply(eng, session, kind, body)
        if outcome == "unmatched":
            set_outcome(session, cb_id, "unmatched", processed=False)
        else:
            set_outcome(session, cb_id, outcome)
    except Exception:
        session.rollback()
        logger.exception("reversal callback processing failed")


def replay_reversal_inbox(eng, session, refs=None, *, older_than_seconds: int = 0, max_age_days: int = 7) -> dict:
    out = {"applied": 0, "duplicate": 0, "still_unmatched": 0}
    q = select(MpesaCallback).where(
        MpesaCallback.kind.in_(("reversal", "reversal_timeout")), MpesaCallback.outcome == "unmatched",
        MpesaCallback.created_at < utcnow() - timedelta(seconds=older_than_seconds),
        MpesaCallback.created_at > utcnow() - timedelta(days=max_age_days))
    if refs:
        q = q.where(MpesaCallback.ref.in_(refs))
    for r in session.execute(q.order_by(MpesaCallback.id).limit(200)).scalars().all():
        try:
            outcome = _apply(eng, session, r.kind, json.loads(r.payload or "{}"))
            if outcome in ("applied", "duplicate"):
                set_outcome(session, r.id, outcome)
                out[outcome] += 1
            else:
                out["still_unmatched"] += 1
        except Exception:
            session.rollback()
            logger.exception("replay of inbox row %s failed", r.id)
    return out


__all__ = ["reverse_payment", "process_reversal_callback", "replay_reversal_inbox", "ReversalStarted", "Payment"]
