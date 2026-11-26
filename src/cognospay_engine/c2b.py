"""C2B: customers paying your paybill/till directly (not initiated by an STK push).

Trust model (different from STK, read this): a C2B confirmation CANNOT be cross-checked with
Safaricom (there is no query API for it). The callback URL secret is the only authentication, so:

* every notification is stored in the inbox and deduplicated on ``TransID`` (claim-first insert);
* the BusinessShortCode must be yours;
* the payment is recorded as ``SUCCESS`` with ``channel='C2B'`` and your ``on_payment_succeeded``
  hook runs, but it is **never paid out automatically** unless you set
  ``EngineSettings.c2b_auto_payout = True``. Restrict the callback routes to Safaricom's source IPs
  at your proxy (or ``create_callback_router(allowed_ips=...)``) before enabling it.
"""
import logging
from decimal import Decimal, InvalidOperation

from sqlalchemy.exc import IntegrityError

from .clock import utcnow
from .inbox import record_callback, set_outcome
from .models import C2BTransaction, Payment, PaymentStatus
from .payouts import disburse
from .phone import mask_phone

logger = logging.getLogger("cognospay_engine.c2b")

ACCEPT = {"ResultCode": "0", "ResultDesc": "Accepted"}
# Daraja's validation rejection codes
REJECT_INVALID_MSISDN = "C2B00011"
REJECT_INVALID_ACCOUNT = "C2B00012"
REJECT_INVALID_AMOUNT = "C2B00013"
REJECT_INVALID_KYC = "C2B00014"
REJECT_INVALID_SHORTCODE = "C2B00015"
REJECT_OTHER = "C2B00016"


def handle_c2b_validation(eng, session, body) -> dict:
    """Answer Safaricom's pre-payment validation. Only called if Safaricom enabled external validation
    for your shortcode. Your ``Hooks.validate_c2b(session, body)`` returns ``True``/``None`` to accept, or a
    rejection code (e.g. ``"C2B00012"`` for an unknown account number) to refuse. An exception in your
    validator REJECTS (and alerts): accepting money you can't attribute is worse than a retried payment."""
    body = body if isinstance(body, dict) else {}
    cb_id = record_callback(session, "c2b_validation", body.get("TransID"), None, body)
    validator = eng.hooks.validate_c2b
    if validator is None:
        set_outcome(session, cb_id, "applied")
        return dict(ACCEPT)
    try:
        verdict = validator(session, body)
    except Exception:
        session.rollback()
        logger.exception("validate_c2b hook failed: rejecting")
        eng.alert("C2B validation hook failed", f"TransID={body.get('TransID')}: the payment was rejected.")
        set_outcome(session, cb_id, "ignored")
        return {"ResultCode": REJECT_OTHER, "ResultDesc": "Rejected"}
    if verdict is None or verdict is True:
        set_outcome(session, cb_id, "applied")
        return dict(ACCEPT)
    code = verdict if isinstance(verdict, str) and verdict.startswith("C2B") else REJECT_OTHER
    set_outcome(session, cb_id, "ignored")
    return {"ResultCode": code, "ResultDesc": "Rejected"}


def process_c2b_confirmation(eng, session, body) -> str:
    """Record one C2B payment. Returns the inbox outcome (applied | duplicate | unmatched | orphan)."""
    try:
        trans_id = str(body["TransID"]).strip()[:64]
        amount = Decimal(str(body["TransAmount"]))
        if not trans_id or amount <= 0:
            raise ValueError("empty TransID or non-positive amount")
    except (KeyError, TypeError, ValueError, InvalidOperation, AttributeError):
        logger.warning("C2B confirmation rejected: malformed body")
        record_callback(session, "c2b", None, None, body if isinstance(body, dict) else {"raw": str(body)[:500]})
        return "orphan"

    cb_id = record_callback(session, "c2b", trans_id, None, body)
    shortcode = str(body.get("BusinessShortCode") or "")
    configured = getattr(getattr(eng.gateway, "config", None), "shortcode", None)
    if configured and shortcode != str(configured):
        logger.error("C2B confirmation for foreign shortcode %s ignored", shortcode)
        eng.alert("C2B confirmation for another shortcode",
                  f"TransID={trans_id} shortcode={shortcode} (yours is {configured}). Ignored: possible forged callback.")
        set_outcome(session, cb_id, "unmatched")
        return "unmatched"

    bill_ref, msisdn = str(body.get("BillRefNumber") or ""), str(body.get("MSISDN") or "")
    merchant_id = None
    if eng.c2b_merchant_resolver is not None:
        try:
            merchant_id = eng.c2b_merchant_resolver(session, shortcode, bill_ref)
        except Exception:
            session.rollback()
            logger.exception("c2b_merchant_resolver failed")

    try:   # CLAIM: the UNIQUE trans_id decides whether this notification is new
        tx = C2BTransaction(trans_id=trans_id, trans_type=body.get("TransactionType"), amount=float(amount),
                            shortcode=shortcode, bill_ref=bill_ref, msisdn=msisdn, created_at=utcnow())
        session.add(tx)
        session.flush()
        pay = Payment(merchant_id=merchant_id, amount=float(amount), phone=msisdn, status=PaymentStatus.SUCCESS,
                      mpesa_receipt=trans_id, reference=bill_ref, channel="C2B", result_desc="c2b_confirmed",
                      created_at=utcnow())
        session.add(pay)
        session.flush()
        tx.payment_id = pay.id
        payment_id = pay.id
        session.commit()
    except IntegrityError:
        session.rollback()
        set_outcome(session, cb_id, "duplicate")
        return "duplicate"

    set_outcome(session, cb_id, "applied")
    logger.info("C2B payment recorded payment_id=%s trans_id=%s from=%s", payment_id, trans_id, mask_phone(msisdn))
    payment = session.get(Payment, payment_id, populate_existing=True)
    eng.fire(session, "on_payment_succeeded", payment)
    if merchant_id is None:
        eng.alert(f"C2B payment {trans_id} matches no merchant",
                  f"payment_id={payment_id} KES {amount} account={bill_ref!r}: attribute it by hand.")
    elif eng.settings.c2b_auto_payout:
        try:
            disburse(eng, session, payment_id, merchant_id, float(amount))
        except Exception:
            session.rollback()
            logger.exception("C2B payout failed for payment_id=%s", payment_id)
    return "applied"


def register_c2b_urls(eng, response_type: str = "Completed"):
    """Register your validation + confirmation URLs with Safaricom (call once per environment)."""
    return eng.gateway.c2b_register_urls(response_type)
