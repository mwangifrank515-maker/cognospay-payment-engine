from types import SimpleNamespace

import pytest

from cognospay_engine import C2BTransaction, DarajaClient, DarajaConfig, Hooks, Payment, PaymentEngine, PayoutRoute
from cognospay_engine.config import production_problems
from cognospay_engine.reconciliation import ensure_disbursements, find_needs_attention
from cognospay_engine.testing import FakeGateway, c2b_confirmation_body
from conftest import SECRET, disb, inbox

SHORTCODE = "600638"


@pytest.fixture()
def gw():
    g = FakeGateway()
    g.config = SimpleNamespace(shortcode=SHORTCODE)
    return g


@pytest.fixture()
def hooked(gw, alerts, events):
    def make(**kw):
        return PaymentEngine(gw, callback_secret=SECRET, payout_resolver=kw.pop("payout_resolver", None),
                             c2b_merchant_resolver=kw.pop("resolver", lambda s, sc, ref: 7 if ref.startswith("INV") else None),
                             hooks=Hooks(alert=lambda s, m: alerts.append((s, m)),
                                         on_payment_succeeded=lambda s, p: events["succeeded"].append(p.id), **kw))
    return make


def payments(db):
    return db.query(Payment).execution_options(populate_existing=True).all()


def test_confirmation_records_a_success_payment_and_fires_the_hook(hooked, db, events):
    e = hooked()
    assert e.handle_c2b_confirmation(db, c2b_confirmation_body("T1", 250, "INV-9")) == "applied"
    p = payments(db)[0]
    assert (p.status, p.channel, p.amount, p.reference, p.mpesa_receipt, p.merchant_id) == ("SUCCESS", "C2B", 250, "INV-9", "T1", 7)
    assert events["succeeded"] == [p.id] and db.query(C2BTransaction).one().payment_id == p.id
    assert inbox(db, "c2b")[-1].outcome == "applied"


def test_duplicate_trans_id_is_recorded_once(hooked, db, events):
    e = hooked()
    for _ in range(3):
        e.handle_c2b_confirmation(db, c2b_confirmation_body("T1", 250, "INV-9"))
    assert len(payments(db)) == 1 and len(events["succeeded"]) == 1
    assert [r.outcome for r in inbox(db, "c2b")] == ["applied", "duplicate", "duplicate"]


def test_concurrent_duplicate_in_another_session(hooked, db, sf):
    e = hooked()
    e.handle_c2b_confirmation(db, c2b_confirmation_body("T1", 250, "INV-9"))
    with sf() as other:
        assert e.handle_c2b_confirmation(other, c2b_confirmation_body("T1", 250, "INV-9")) == "duplicate"
    assert len(payments(db)) == 1


def test_never_paid_out_automatically_by_default(hooked, db, gw):
    e = hooked(payout_resolver=lambda s, m: PayoutRoute("till", "555"))
    e.handle_c2b_confirmation(db, c2b_confirmation_body("T1", 250, "INV-9"))
    assert not gw.b2b and disb(db, payments(db)[0].id) is None
    from datetime import timedelta

    from cognospay_engine.clock import utcnow
    assert ensure_disbursements(e, db, utcnow() + timedelta(hours=1)) == 0       # the reconciler must not either


def test_opt_in_auto_payout(hooked, db, gw):
    e = hooked(payout_resolver=lambda s, m: PayoutRoute("till", "555", 0.02))
    e.settings.c2b_auto_payout = True
    e.handle_c2b_confirmation(db, c2b_confirmation_body("T1", 1000, "INV-9"))
    assert gw.b2b == [("till", 980.0, "555", f"PAY-{payments(db)[0].id}")]


def test_unattributable_payment_is_recorded_alerted_and_listed(hooked, db, alerts, gw):
    e = hooked(payout_resolver=lambda s, m: PayoutRoute("till", "555"))
    e.settings.c2b_auto_payout = True
    e.handle_c2b_confirmation(db, c2b_confirmation_body("T9", 80, "UNKNOWN-REF"))
    p = payments(db)[0]
    assert p.merchant_id is None and p.status == "SUCCESS" and not gw.b2b
    assert any("matches no merchant" in s for s, _ in alerts) and find_needs_attention(e, db)["c2b_unmatched_merchant"] == 1


def test_foreign_shortcode_is_ignored_and_alerted(hooked, db, alerts):
    e = hooked()
    assert e.handle_c2b_confirmation(db, c2b_confirmation_body("T1", 100, "INV-1", shortcode="999999")) == "unmatched"
    assert payments(db) == [] and any("another shortcode" in s for s, _ in alerts)


@pytest.mark.parametrize("body", [{}, None, [], {"TransID": "x"}, {"TransID": "x", "TransAmount": "abc"},
                                  {"TransID": "x", "TransAmount": "-5"}, {"TransID": "", "TransAmount": "5"}])
def test_malformed_confirmations_are_stored_not_raised(hooked, db, body):
    assert hooked().handle_c2b_confirmation(db, body) == "orphan" and payments(db) == []


def test_validation_accepts_by_default_and_follows_the_hook(hooked, db, alerts):
    assert hooked().handle_c2b_validation(db, c2b_confirmation_body()) == {"ResultCode": "0", "ResultDesc": "Accepted"}
    rej = hooked(validate_c2b=lambda s, b: "C2B00012" if b["BillRefNumber"] == "BAD" else True)
    assert rej.handle_c2b_validation(db, c2b_confirmation_body(bill_ref="BAD"))["ResultCode"] == "C2B00012"
    assert rej.handle_c2b_validation(db, c2b_confirmation_body(bill_ref="OK"))["ResultCode"] == "0"
    assert hooked(validate_c2b=lambda s, b: False).handle_c2b_validation(db, {})["ResultCode"] == "C2B00016"


def test_a_crashing_validator_rejects_and_alerts(hooked, db, alerts):
    def boom(s, b): raise RuntimeError("db down")
    assert hooked(validate_c2b=boom).handle_c2b_validation(db, c2b_confirmation_body())["ResultCode"] == "C2B00016"
    assert any("validation hook failed" in s for s, _ in alerts)


def test_register_urls_delegates(hooked, gw):
    assert hooked().register_c2b_urls("Cancelled")["ResponseCode"] == "0" and gw.c2b_registered == ["Cancelled"]


# ── the client side of the new Daraja calls ──────────────────────────────────
CFG = DarajaConfig("k", "s", SHORTCODE, "pk", "https://pay.example.com", "s" * 30, initiator_name="api",
                   security_credential="cred")


class Resp:
    def __init__(self, body): self.status_code, self._b, self.text = 200, body, str(body)
    def json(self): return self._b


class Http:
    def __init__(self): self.posts = []
    def get(self, url, **kw): return Resp({"access_token": "t", "expires_in": "3599"})
    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append((url, json))
        return Resp({"ResponseCode": "0", "ConversationID": "AG_1"})


def test_daraja_payloads_for_b2c_reversal_and_c2b():
    h = Http()
    c = DarajaClient(CFG, http=h)
    c.b2c(500, "254712345678", "BusinessPayment", "orig-1", "x", "")
    url, p = h.posts[-1]
    assert url.endswith("/mpesa/b2c/v1/paymentrequest") and p["PartyB"] == "254712345678" and p["PartyA"] == SHORTCODE
    assert p["OriginatorConversationID"] == "orig-1" and p["CommandID"] == "BusinessPayment" and "Occasion" not in p
    assert len(p["Remarks"]) >= 2 and p["ResultURL"].endswith("/callback/b2c/" + "s" * 30)
    assert p["QueueTimeOutURL"].endswith("/callback/b2c-timeout/" + "s" * 30)
    c.reverse("RCP9", 100, "Refund", "Dup")
    url, p = h.posts[-1]
    assert url.endswith("/mpesa/reversal/v1/request") and p["CommandID"] == "TransactionReversal"
    assert (p["TransactionID"], p["ReceiverParty"], p["RecieverIdentifierType"], p["Occasion"]) == ("RCP9", SHORTCODE, "11", "Dup")
    assert p["ResultURL"].endswith("/callback/reversal/" + "s" * 30)
    c.c2b_register_urls("Completed")
    url, p = h.posts[-1]
    assert url.endswith("/mpesa/c2b/v2/registerurl") and p["ShortCode"] == SHORTCODE and p["ResponseType"] == "Completed"
    assert p["ConfirmationURL"].endswith("/callback/c2b-confirmation/" + "s" * 30)
    assert p["ValidationURL"].endswith("/callback/c2b-validation/" + "s" * 30)
    c.c2b_simulate(10, "254712345678", "INV-1")
    assert h.posts[-1][0].endswith("/mpesa/c2b/v2/simulate") and h.posts[-1][1]["BillRefNumber"] == "INV-1"


def test_b2c_and_reversal_outcome_classes():
    import requests

    class NoToken(Http):
        def get(self, url, **kw): return type("R", (), {"status_code": 500, "text": "", "json": lambda s: {}})()

    class Boom(Http):
        def post(self, *a, **k): raise requests.ConnectionError()
    assert DarajaClient(CFG, http=NoToken()).b2c(5, "254712345678", "BusinessPayment", "o")["_not_sent"] is True
    assert DarajaClient(CFG, http=Boom()).b2c(5, "254712345678", "BusinessPayment", "o") is None
    assert DarajaClient(CFG, http=NoToken()).reverse("R", 5)["_not_sent"] is True
    assert DarajaClient(CFG, http=Boom()).reverse("R", 5) is None


def test_production_check_flags_the_word_mpesa_in_c2b_urls():
    bad = DarajaConfig("k", "s", "600123", "pk", "https://mpesa.example.com", "x" * 30, environment="production",
                       initiator_name="a", security_credential="c")
    assert any("mpesa" in p for p in production_problems(bad, c2b=True))
    assert not any("mpesa" in p for p in production_problems(bad, c2b=False))
