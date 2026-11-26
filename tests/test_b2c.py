import pytest

from cognospay_engine import (B2CPayout, Hooks, IdempotencyConflict, InvalidAmount, InvalidPhone, InvalidRequest,
                              PaymentEngine, RetryNotAllowed)
from cognospay_engine.reconciliation import find_needs_attention
from cognospay_engine.testing import FakeGateway, result_body
from conftest import SECRET


@pytest.fixture()
def settled():
    return []


@pytest.fixture()
def beng(gw, alerts, settled):
    return PaymentEngine(gw, callback_secret=SECRET, hooks=Hooks(
        alert=lambda s, m: alerts.append((s, m)), on_b2c_settled=lambda sess, p: settled.append((p.id, p.status))))


def row(db, key="W-1"):
    return db.query(B2CPayout).filter_by(idempotency_key=key).execution_options(populate_existing=True).one()


def send(beng, db, key="W-1", **kw):
    args = dict(merchant_id=1, phone="0712345678", amount=500, idempotency_key=key)
    args.update(kw)
    return beng.send_b2c(db, **args)


def test_send_records_claims_first_and_goes_pending(beng, db, gw):
    r = send(beng, db)
    assert (r.status, r.created) == ("pending", True)
    assert gw.b2c_calls == [(500, "254712345678", "BusinessPayment", row(db).originator_conversation_id)]
    assert row(db).conversation_id == "AG_B2C_1"


def test_result_callback_settles_by_originator_id_and_fires_hook_once(beng, db, gw, settled):
    send(beng, db)
    orig = row(db).originator_conversation_id
    beng.handle_b2c_callback(db, result_body("AG_B2C_1", 0, "NLJ41HAY6Q", originator_id=orig))
    beng.handle_b2c_callback(db, result_body("AG_B2C_1", 0, "NLJ41HAY6Q", originator_id=orig))   # Safaricom repeats it
    r = row(db)
    assert (r.status, r.mpesa_receipt) == ("sent", "NLJ41HAY6Q") and len(settled) == 1


def test_failed_result_marks_failed(beng, db, settled):
    send(beng, db)
    beng.handle_b2c_callback(db, result_body("AG_B2C_1", 2001, "", "The initiator information is invalid."))
    assert (row(db).status, row(db).result_desc) == ("failed", "The initiator information is invalid.")
    assert settled == [(row(db).id, "failed")]


def test_same_key_same_params_is_idempotent_and_never_sends_twice(beng, db, gw):
    a, b = send(beng, db), send(beng, db)
    assert (a.payout_id, a.created, b.created) == (b.payout_id, True, False) and len(gw.b2c_calls) == 1
    assert db.query(B2CPayout).count() == 1


@pytest.mark.parametrize("change", [{"amount": 501}, {"phone": "0722000111"}, {"merchant_id": 2},
                                    {"command_id": "SalaryPayment"}])
def test_same_key_different_params_is_refused(beng, db, change):
    send(beng, db)
    with pytest.raises(IdempotencyConflict):
        send(beng, db, **change)


def test_two_sessions_racing_on_one_key_send_once(beng, db, sf, gw):
    send(beng, db)
    with sf() as other:
        again = send(beng, other)
    assert again.created is False and len(gw.b2c_calls) == 1


def test_validation(beng, db, gw):
    for kw, exc in (({"amount": 10.5}, InvalidAmount), ({"phone": "12"}, InvalidPhone), ({"idempotency_key": ""}, InvalidRequest),
                    ({"idempotency_key": "x" * 129}, InvalidRequest), ({"command_id": "Nope"}, InvalidRequest)):
        with pytest.raises(exc):
            send(beng, db, **({"key": "K"} | kw) if "idempotency_key" not in kw else kw)
    assert not gw.b2c_calls


def test_timeout_is_ambiguous_alerts_and_is_not_retried_without_confirmation(beng, db, gw, alerts):
    gw.b2c_no_answer = True
    r = send(beng, db)
    assert (r.status, r.result_desc) == ("failed", "api_error") and any("outcome unknown" in s for s, _ in alerts)
    with pytest.raises(RetryNotAllowed):
        beng.retry_b2c(db, r.payout_id)
    assert find_needs_attention(beng, db)["b2c_ambiguous"] == 1
    gw.b2c_no_answer = False
    again = beng.retry_b2c(db, r.payout_id, allow_ambiguous=True)      # operator checked the portal
    assert again.status == "pending" and row(db).attempts == 2 and len(gw.b2c_calls) == 2


def test_explicit_rejection_can_be_retried_under_the_same_key(beng, db, gw):
    gw.b2c_result = {"ResponseCode": "2001", "ResponseDescription": "bad initiator"}
    r = send(beng, db)
    assert (r.status, r.result_desc) == ("failed", "bad initiator")
    gw.b2c_result = None
    assert beng.retry_b2c(db, r.payout_id).status == "pending" and row(db).attempts == 2
    with pytest.raises(RetryNotAllowed):
        beng.retry_b2c(db, r.payout_id)                                  # no longer failed


def test_queue_timeout_callback_is_ambiguous_and_alerts(beng, db, alerts, settled):
    send(beng, db)
    beng.handle_b2c_callback(db, {"Result": {"ConversationID": "AG_B2C_1", "ResultCode": 1, "ResultDesc": "t"}}, "b2c_timeout")
    assert (row(db).status, row(db).result_desc) == ("failed", "queue_timeout")
    assert any("timed out" in s for s, _ in alerts) and settled
    with pytest.raises(RetryNotAllowed):
        beng.retry_b2c(db, row(db).id)


def test_a_result_that_arrives_while_the_call_is_in_flight_is_not_lost_or_overwritten(db, alerts, settled):
    class Racy(FakeGateway):
        def b2c(self, amount, phone, command_id, originator_conversation_id, remarks="", occasion=""):
            e.handle_b2c_callback(db, result_body("AG_FAST", 0, "FASTRCP", originator_id=originator_conversation_id))
            return self._accept("FAST", 1, originator_conversation_id) | {"ConversationID": "AG_FAST"}
    e = PaymentEngine(Racy(), callback_secret=SECRET, hooks=Hooks(on_b2c_settled=lambda s, p: settled.append(p.status)))
    r = e.send_b2c(db, merchant_id=1, phone="0712345678", amount=100, idempotency_key="R")
    assert r.status == "sent" and row(db, "R").mpesa_receipt == "FASTRCP" and settled == ["sent"]


def test_unmatched_result_is_kept_and_replayed_by_the_reconciler(beng, db):
    from datetime import timedelta

    from cognospay_engine import MpesaCallback
    from cognospay_engine.clock import utcnow
    beng.handle_b2c_callback(db, result_body("AG_LATE", 0, "LATERCP", originator_id="orig-xyz"))
    assert db.query(MpesaCallback).filter_by(kind="b2c").one().outcome == "unmatched"
    db.add(B2CPayout(idempotency_key="L", merchant_id=1, phone="254712345678", amount=50, status="pending",
                     originator_conversation_id="orig-xyz", conversation_id="AG_LATE"))
    db.query(MpesaCallback).update({"created_at": utcnow() - timedelta(minutes=5)})
    db.commit()
    beng.reconcile(db)
    assert row(db, "L").status == "sent"


def test_pending_over_an_hour_needs_attention(beng, db):
    from datetime import timedelta

    from cognospay_engine.clock import utcnow
    send(beng, db)
    db.query(B2CPayout).update({"created_at": utcnow() - timedelta(hours=2)})
    db.commit()
    assert find_needs_attention(beng, db)["b2c_pending_over_1h"] == 1
