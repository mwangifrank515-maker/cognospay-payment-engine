import pytest

from cognospay_engine import (Disbursement, Hooks, PaymentEngine, PaymentNotFound, Reversal,
                              ReversalNotAllowed)
from cognospay_engine.payouts import disburse
from cognospay_engine.reconciliation import ensure_disbursements, find_needs_attention, retry_failed_disbursements
from cognospay_engine.testing import FakeGateway, result_body
from conftest import SECRET, disb, make_payment, pay, stk_body


@pytest.fixture()
def reversed_events():
    return []


@pytest.fixture()
def ceng(gw, alerts, events, reversed_events):
    """Collect-only engine: no merchant payouts, so a collected payment can be refunded."""
    return PaymentEngine(gw, callback_secret=SECRET, hooks=Hooks(
        alert=lambda s, m: alerts.append((s, m)), on_payment_succeeded=lambda sess, p: events["succeeded"].append(p.id),
        on_payment_reversed=lambda sess, p: reversed_events.append(p.id)))


def collected(ceng, db, amount=100):
    pid, cid = make_payment(db, amount)
    ceng.handle_stk_callback(db, stk_body(cid, amount, receipt="RCP9"))
    assert pay(db, pid).status == "SUCCESS"
    return pid


def rev(db, pid):
    return db.query(Reversal).filter_by(payment_id=pid).execution_options(populate_existing=True).one()


def test_happy_refund(ceng, db, gw, reversed_events):
    pid = collected(ceng, db)
    r = ceng.reverse_payment(db, pid, remarks="Duplicate payment")
    assert (r.status, r.created) == ("pending", True)
    assert gw.reversals == [("RCP9", 100)] and pay(db, pid).status == "reversing"
    orig = rev(db, pid).originator_conversation_id
    ceng.handle_reversal_callback(db, result_body("AG_REV_1", 0, "REVRCP", originator_id=orig))
    ceng.handle_reversal_callback(db, result_body("AG_REV_1", 0, "REVRCP", originator_id=orig))   # repeated
    assert pay(db, pid).status == "REVERSED" and rev(db, pid).status == "sent" and reversed_events == [pid]


def test_reversal_is_idempotent(ceng, db, gw):
    pid = collected(ceng, db)
    a, b = ceng.reverse_payment(db, pid), ceng.reverse_payment(db, pid)
    assert (a.reversal_id, a.created, b.created) == (b.reversal_id, True, False) and len(gw.reversals) == 1


def test_refusals(ceng, db, gw):
    with pytest.raises(PaymentNotFound):
        ceng.reverse_payment(db, 999)
    pending, _ = make_payment(db, 100)
    with pytest.raises(ReversalNotAllowed, match="Only SUCCESS"):
        ceng.reverse_payment(db, pending)
    no_receipt, _ = make_payment(db, 100, status="SUCCESS")                  # settled by the reconciler: no receipt yet
    with pytest.raises(ReversalNotAllowed, match="receipt"):
        ceng.reverse_payment(db, no_receipt)
    assert not gw.reversals


def test_refused_when_the_merchant_payout_is_in_flight_or_sent(eng, db, gw):
    pid, cid = make_payment(db, 100)
    eng.handle_stk_callback(db, stk_body(cid, 100))                          # paid out (pending)
    with pytest.raises(ReversalNotAllowed, match="already in flight"):
        eng.reverse_payment(db, pid)
    eng.handle_b2b_callback(db, {"Result": {"ConversationID": "AG_1", "ResultCode": 0, "ResultDesc": "ok"}})
    with pytest.raises(ReversalNotAllowed):
        eng.reverse_payment(db, pid)
    assert not gw.reversals and pay(db, pid).status == "SUCCESS"


def test_a_failed_payout_is_parked_during_the_refund_and_never_resent(eng, db, gw):
    gw.b2b_result = {"ResponseCode": "2001", "ResponseDescription": "bad initiator"}
    pid, cid = make_payment(db, 100)
    eng.handle_stk_callback(db, stk_body(cid, 100, receipt="RCP1"))
    assert disb(db, pid).status == "failed"
    eng.reverse_payment(db, pid)
    assert disb(db, pid).status == "cancelled"
    from datetime import timedelta

    from cognospay_engine.clock import utcnow
    assert retry_failed_disbursements(eng, db, utcnow() + timedelta(days=2)) == 0 and len(gw.b2b) == 1


def test_a_definitely_failed_reversal_restores_the_payment_and_the_parked_payout(eng, db, gw, alerts):
    gw.b2b_result = {"ResponseCode": "2001", "ResponseDescription": "bad initiator"}
    pid, cid = make_payment(db, 100)
    eng.handle_stk_callback(db, stk_body(cid, 100, receipt="RCP1"))
    eng.reverse_payment(db, pid)
    orig = rev(db, pid).originator_conversation_id
    eng.handle_reversal_callback(db, result_body("AG_REV_1", 2001, "", "Insufficient balance", originator_id=orig))
    assert pay(db, pid).status == "SUCCESS" and rev(db, pid).status == "failed"
    assert disb(db, pid).status == "failed" and disb(db, pid).result_desc == "reversal_failed_restored"
    assert any("Reversal" in s and "failed" in s for s, _ in alerts)


def test_explicit_rejection_restores_immediately_and_allows_a_fresh_attempt(ceng, db, gw):
    pid = collected(ceng, db)
    gw.reverse_result = {"ResponseCode": "2001", "ResponseDescription": "Insufficient funds"}
    r = ceng.reverse_payment(db, pid)
    assert (r.status, r.result_desc) == ("failed", "Insufficient funds") and pay(db, pid).status == "SUCCESS"
    gw.reverse_result = None
    again = ceng.reverse_payment(db, pid)
    assert again.created is True and again.reversal_id == r.reversal_id and again.status == "pending"
    assert len(gw.reversals) == 2 and pay(db, pid).status == "reversing"


def test_timeout_is_ambiguous_payment_stays_reversing_and_is_never_retried(ceng, db, gw, alerts):
    pid = collected(ceng, db)
    gw.reverse_no_answer = True
    r = ceng.reverse_payment(db, pid)
    assert (r.status, r.result_desc) == ("failed", "api_error") and pay(db, pid).status == "reversing"
    assert any("outcome unknown" in s for s, _ in alerts)
    gw.reverse_no_answer = False
    again = ceng.reverse_payment(db, pid)                                    # asking again must NOT call Safaricom
    assert again.created is False and len(gw.reversals) == 1
    assert find_needs_attention(ceng, db)["reversals_ambiguous"] == 1


def test_queue_timeout_callback_keeps_the_payment_reversing_and_alerts(ceng, db, alerts):
    pid = collected(ceng, db)
    ceng.reverse_payment(db, pid)
    ceng.handle_reversal_callback(db, {"Result": {"ConversationID": "AG_REV_1", "ResultCode": 1}}, "reversal_timeout")
    assert pay(db, pid).status == "reversing" and rev(db, pid).result_desc == "queue_timeout"
    assert any("timed out" in s for s, _ in alerts)


def test_no_payout_is_ever_created_for_a_reversing_or_reversed_payment(eng, db, gw):
    pid, _ = make_payment(db, 100, status="reversing")
    disburse(eng, db, pid, 1, 100.0)
    done, _ = make_payment(db, 100, status="REVERSED")
    disburse(eng, db, done, 1, 100.0)
    assert disb(db, pid) is None and disb(db, done) is None and not gw.b2b
    from datetime import timedelta

    from cognospay_engine.clock import utcnow
    assert ensure_disbursements(eng, db, utcnow() + timedelta(hours=1)) == 0


def test_payout_claimed_second_stands_down_when_a_refund_started_in_between(eng, db, gw):
    """The payout passed its first check while SUCCESS; a reversal then claimed the payment before
    the payout's claim row was verified. The payout must cancel itself, not send."""
    from cognospay_engine import Payment
    pid, _ = make_payment(db, 100, status="SUCCESS")
    calls = {"n": 0}
    real = eng.payout_resolver

    def resolver(session, mid):                       # runs between the two status checks
        calls["n"] += 1
        session.query(Payment).filter_by(id=pid).update({"status": "reversing"})
        session.commit()
        return real(session, mid)
    eng.payout_resolver = resolver
    disburse(eng, db, pid, 1, 100.0)
    d = db.query(Disbursement).filter_by(payment_id=pid).one()
    assert (d.status, d.result_desc) == ("cancelled", "payment_not_success") and not gw.b2b


def test_a_result_arriving_while_the_reversal_call_is_in_flight_is_applied(db, reversed_events):
    class Racy(FakeGateway):
        def reverse(self, transaction_id, amount, remarks="", occasion=""):
            self.reversals.append((transaction_id, amount))
            e.handle_reversal_callback(db, result_body("AG_QUICK", 0, "QRCP", originator_id=self.cur))
            return {"ResponseCode": "0", "ConversationID": "AG_QUICK", "OriginatorConversationID": self.cur}
    gw = Racy()
    e = PaymentEngine(gw, callback_secret=SECRET, hooks=Hooks(on_payment_reversed=lambda s, p: reversed_events.append(p.id)))
    pid, cid = make_payment(db, 100)
    e.handle_stk_callback(db, stk_body(cid, 100, receipt="RCPQ"))
    gw.cur = None

    orig_dispatch = __import__("cognospay_engine.reversals", fromlist=["x"])._dispatch

    def patched(eng_, session, rid):
        gw.cur = session.query(Reversal).filter_by(id=rid).one().originator_conversation_id
        return orig_dispatch(eng_, session, rid)
    import cognospay_engine.reversals as R
    R._dispatch = patched
    try:
        r = e.reverse_payment(db, pid)
    finally:
        R._dispatch = orig_dispatch
    assert r.status == "sent" and pay(db, pid).status == "REVERSED" and reversed_events == [pid]
