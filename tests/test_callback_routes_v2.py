import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from cognospay_engine import Hooks, PaymentEngine
from cognospay_engine.contrib.fastapi import create_callback_router
from cognospay_engine.testing import FakeGateway, c2b_confirmation_body, result_body
from conftest import SECRET, inbox, make_payment, pay, stk_body


def build(sf, **router_kw):
    gw = FakeGateway()
    gw.config = SimpleNamespace(shortcode="600638")
    e = PaymentEngine(gw, callback_secret=SECRET, c2b_merchant_resolver=lambda s, sc, ref: 7,
                      hooks=Hooks(validate_c2b=lambda s, b: "C2B00012" if b.get("BillRefNumber") == "BAD" else True))

    def get_db():
        with sf() as s:
            yield s
    app = FastAPI()
    app.include_router(create_callback_router(e, get_db, **router_kw))
    return e, gw, TestClient(app)


def test_every_new_route_exists_checks_the_secret_and_accepts_garbage(sf):
    _, _, c = build(sf)
    for path in ("b2c", "b2c-timeout", "reversal", "reversal-timeout", "c2b-confirmation"):
        assert c.post(f"/callback/{path}/wrong", json={}).status_code == 404, path
        r = c.post(f"/callback/{path}/{SECRET}", content=b"not json")
        assert r.status_code == 200 and r.json() == {"ResultCode": 0, "ResultDesc": "Accepted"}, path
        assert c.post(f"/callback/{path}/{SECRET}", json={"junk": 1}).status_code == 200, path
    assert c.post("/callback/c2b-validation/wrong", json={}).status_code == 404


def test_c2b_confirmation_and_validation_over_http(sf, db):
    _, _, c = build(sf)
    assert c.post(f"/callback/c2b-validation/{SECRET}", json=c2b_confirmation_body(bill_ref="BAD")).json()["ResultCode"] == "C2B00012"
    assert c.post(f"/callback/c2b-validation/{SECRET}", json=c2b_confirmation_body(bill_ref="OK")).json()["ResultCode"] == "0"
    assert c.post(f"/callback/c2b-confirmation/{SECRET}", json=c2b_confirmation_body("T77", 300, "OK")).status_code == 200
    from cognospay_engine import Payment
    p = db.query(Payment).one()
    assert (p.channel, p.amount, p.merchant_id) == ("C2B", 300, 7)
    assert [r.outcome for r in inbox(db, "c2b")] == ["applied"]


def test_b2c_result_over_http_settles_the_payout(sf, db):
    e, gw, c = build(sf)
    with sf() as s:
        out = e.send_b2c(s, merchant_id=1, phone="0712345678", amount=100, idempotency_key="K1")
        orig = s.get(__import__("cognospay_engine").B2CPayout, out.payout_id).originator_conversation_id
    assert c.post(f"/callback/b2c/{SECRET}", json=result_body("AG_B2C_1", 0, "RCPB", originator_id=orig)).status_code == 200
    from cognospay_engine import B2CPayout
    assert db.query(B2CPayout).execution_options(populate_existing=True).one().status == "sent"


def test_allowed_ips_restrict_every_route_including_stk(sf, db):
    e, gw, c = build(sf, allowed_ips={"203.0.113.9"})
    pid, cid = make_payment(db, 100)
    assert c.post(f"/callback/stk/{SECRET}", json=stk_body(cid, 100)).status_code == 404
    assert c.post(f"/callback/c2b-confirmation/{SECRET}", json={}).status_code == 404
    assert pay(db, pid).status == "pending"


def test_allowed_ip_passes_and_forwarded_for_is_only_trusted_when_asked(sf, db):
    _, _, ok = build(sf, allowed_ips={"testclient"})
    assert ok.post(f"/callback/c2b-confirmation/{SECRET}", json={}).status_code == 200
    _, _, spoofable = build(sf, allowed_ips={"203.0.113.9"})                      # header ignored by default
    assert spoofable.post(f"/callback/c2b-confirmation/{SECRET}", json={}, headers={"x-forwarded-for": "203.0.113.9"}).status_code == 404
    _, _, trusting = build(sf, allowed_ips={"203.0.113.9"}, trust_forwarded_for=True)
    assert trusting.post(f"/callback/c2b-confirmation/{SECRET}", json={}, headers={"x-forwarded-for": "203.0.113.9, 10.0.0.1"}).status_code == 200
