"""B2C: send money from your shortcode to a customer's phone (refunds, withdrawals, salaries).

Same safety shape as merchant payouts:

* ``idempotency_key`` is UNIQUE and the row is inserted BEFORE Safaricom is called, so a retried
  HTTP request, a double click or two workers can never send twice. The same key with the same
  parameters returns the original payout; with different parameters it is refused.
* An answer we could not read (timeout) is AMBIGUOUS: money may have moved. It is reported to a
  human and never retried automatically.
* The final outcome comes from the result callback, matched by the originator conversation id we
  generated before sending (so a result that beats our bookkeeping still matches).
"""
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from .clock import utcnow
from .constants import AMBIGUOUS_DESCS
from .errors import IdempotencyConflict, InvalidRequest, RetryNotAllowed
from .fees import require_whole_shillings
from .inbox import parse_result, record_callback, set_outcome
from .models import B2CPayout, MpesaCallback
from .phone import mask_phone, normalize_msisdn

logger = logging.getLogger("cognospay_engine.b2c")

COMMANDS = ("BusinessPayment", "SalaryPayment", "PromotionPayment")


@dataclass(frozen=True)
class B2CSent:
    payout_id: int
    status: str            # initiating | pending | sent | failed
    result_desc: str | None
    created: bool          # False = the idempotency key had been used already; this is the original


def _fetch(session, payout_id):
    return session.execute(select(B2CPayout).where(B2CPayout.id == payout_id)
                           .execution_options(populate_existing=True)).scalar_one_or_none()


def _dispatch(eng, session, payout_id: int) -> B2CPayout:
    """Send the claimed row to Safaricom and record the immediate answer."""
    row = _fetch(session, payout_id)
    try:
        result = eng.gateway.b2c(int(row.amount), row.phone, row.command_id, row.originator_conversation_id,
                                 row.remarks or "Payout", "")
    except Exception:
        logger.exception("B2C call raised for payout_id=%s", payout_id)
        result = None

    accepted = bool(result) and str(result.get("ResponseCode")) == "0"
    desc = ((result.get("ResponseDescription") or result.get("errorMessage") or "rejected") if result else "api_error")
    conv = (result or {}).get("ConversationID")
    orig = (result or {}).get("OriginatorConversationID") or row.originator_conversation_id
    # Guarded: a result callback may already have settled this row while the call was in flight.
    session.execute(update(B2CPayout).where(B2CPayout.id == payout_id, B2CPayout.status == "initiating").values(
        status="pending" if accepted else "failed", result_desc=desc))
    session.execute(update(B2CPayout).where(B2CPayout.id == payout_id).values(
        conversation_id=conv, originator_conversation_id=orig))
    session.commit()
    logger.info("b2c payout_id=%s merchant=%s to=%s amount=%s accepted=%s", payout_id, row.merchant_id,
                mask_phone(row.phone), row.amount, accepted)

    if accepted:
        try:      # a very fast result callback may have beaten this UPDATE
            replay_b2c_inbox(eng, session, [i for i in (conv, orig) if i])
        except Exception:
            session.rollback()
            logger.exception("b2c inbox replay failed for payout_id=%s", payout_id)
    elif desc == "api_error":
        eng.alert(f"B2C payout #{payout_id} outcome unknown",
                  f"payout_id={payout_id} to {mask_phone(row.phone)} KES {row.amount}: Safaricom did not answer. "
                  "Money MAY have moved: check the portal before sending again. It will not be retried automatically.")
    return _fetch(session, payout_id)


def send_b2c(eng, session, *, merchant_id, phone, amount, idempotency_key, command_id="BusinessPayment",
             remarks="Payout") -> B2CSent:
    """Send ``amount`` KES to ``phone``. ``idempotency_key`` is YOURS (a withdrawal/refund id):
    reuse it on every retry. The final result arrives on the callback; watch ``Hooks.on_b2c_settled``."""
    key = str(idempotency_key or "").strip()
    if not key or len(key) > 128:
        raise InvalidRequest("idempotency_key is required (1-128 characters)")
    if command_id not in COMMANDS:
        raise InvalidRequest(f"command_id must be one of {', '.join(COMMANDS)}")
    phone = normalize_msisdn(phone)
    amt = require_whole_shillings(amount)

    try:
        row = B2CPayout(idempotency_key=key, merchant_id=merchant_id, phone=phone, amount=float(amt),
                        command_id=command_id, remarks=remarks, status="initiating", result_desc="initiating",
                        originator_conversation_id=str(uuid.uuid4()), created_at=utcnow())
        session.add(row)
        session.commit()
        payout_id = row.id
    except IntegrityError:
        session.rollback()
        existing = session.execute(select(B2CPayout).where(B2CPayout.idempotency_key == key)
                                   .execution_options(populate_existing=True)).scalar_one()
        same = (existing.phone == phone and abs(float(existing.amount) - amt) < 0.005
                and existing.command_id == command_id and str(existing.merchant_id) == str(merchant_id))
        if not same:
            raise IdempotencyConflict() from None
        return B2CSent(existing.id, existing.status, existing.result_desc, False)

    out = _dispatch(eng, session, payout_id)
    return B2CSent(out.id, out.status, out.result_desc, True)


def retry_b2c(eng, session, payout_id: int, *, allow_ambiguous: bool = False) -> B2CSent:
    """Re-send a FAILED payout under the same idempotency key.

    Refused for ambiguous failures (``api_error``/``queue_timeout``/``initiating``) unless
    ``allow_ambiguous=True``, which you pass ONLY after confirming in the Safaricom portal that
    the money did not move."""
    row = _fetch(session, payout_id)
    if row is None:
        raise InvalidRequest("payout not found")
    if row.status != "failed":
        raise RetryNotAllowed(f"Only failed payouts can be retried (this one is {row.status})")
    if (row.result_desc or "") in AMBIGUOUS_DESCS and not allow_ambiguous:
        raise RetryNotAllowed("This failure is ambiguous: money may have moved. Check the Safaricom portal, "
                              "then retry with allow_ambiguous=True")
    won = session.execute(update(B2CPayout).where(B2CPayout.id == payout_id, B2CPayout.status == "failed").values(
        status="initiating", result_desc="initiating", conversation_id=None,
        originator_conversation_id=str(uuid.uuid4()), attempts=B2CPayout.attempts + 1))
    session.commit()
    if won.rowcount == 0:
        raise RetryNotAllowed("Another retry already started")
    out = _dispatch(eng, session, payout_id)
    return B2CSent(out.id, out.status, out.result_desc, True)


# ── results ──────────────────────────────────────────────────────────────────
def _match(ids):
    return or_(B2CPayout.conversation_id.in_(ids), B2CPayout.originator_conversation_id.in_(ids))


def _apply(eng, session, kind: str, body) -> str:
    """-> applied | duplicate | unmatched | orphan"""
    conv, orig, status, receipt, desc, _ = parse_result(body)
    ids = [i for i in (conv, orig) if i]
    if not ids:
        return "orphan"
    values = ({"status": "failed", "result_desc": "queue_timeout"} if kind == "b2c_timeout"
              else {"status": status, "mpesa_receipt": receipt, "result_desc": desc})
    res = session.execute(update(B2CPayout).where(_match(ids), B2CPayout.status.in_(("initiating", "pending")))
                          .values(**values))
    session.commit()
    if res.rowcount:
        row = session.execute(select(B2CPayout).where(_match(ids)).execution_options(populate_existing=True)).scalars().first()
        if kind == "b2c_timeout":
            eng.alert(f"B2C payout #{row.id} timed out in Safaricom's queue",
                      "Money may or may not have moved. Check the portal; it will not be retried automatically.")
        eng.fire(session, "on_b2c_settled", row)
        return "applied"
    exists = session.execute(select(B2CPayout.id).where(_match(ids)).limit(1)).first() is not None
    return "duplicate" if exists else "unmatched"


def process_b2c_callback(eng, session, body, kind: str = "b2c") -> None:
    try:
        conv, orig, _, _, _, code = parse_result(body)
        cb_id = record_callback(session, kind, orig or conv, code, body)
        outcome = _apply(eng, session, kind, body)
        if outcome == "unmatched":
            logger.warning("%s callback %s matched no payout yet: kept for replay", kind, orig or conv)
            set_outcome(session, cb_id, "unmatched", processed=False)
        else:
            set_outcome(session, cb_id, outcome)
    except Exception:
        session.rollback()
        logger.exception("B2C callback processing failed")


def replay_b2c_inbox(eng, session, refs=None, *, older_than_seconds: int = 0, max_age_days: int = 7) -> dict:
    out = {"applied": 0, "duplicate": 0, "still_unmatched": 0}
    q = select(MpesaCallback).where(
        MpesaCallback.kind.in_(("b2c", "b2c_timeout")), MpesaCallback.outcome == "unmatched",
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
