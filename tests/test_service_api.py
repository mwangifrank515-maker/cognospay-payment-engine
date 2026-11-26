import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient
from service_helpers import SECRET, add_key, add_merchant, auth, make_env

from cognospay_engine import B2CPayout, Disbursement, Payment
from cognospay_engine.service.models import ApiKey, WebhookEvent
from cognospay_engine.testing import b2b_result_body, result_body, stk_callback_body


@pytest.fixture()
def world(env):
    a, b = add_merchant(env, "A", "555111"), add_merchant(env, "B", "666222", fee=0.05)
    return env, TestClient(env.app), {"admin": add_key(env), "a": add_key(env, a), "b": add_key(env, b), "ma": a, "mb": b}


def pay(c, key, **kw):
    body = {"phone": "0712345678", "amount": 100, **kw}
    return c.post("/v1/payments", json=body, headers=auth(key))


# ── auth ─────────────────────────────────────────────────────────────────────
def test_authentication(world):
    env, c, k = world
    assert c.get("/v1/me").status_code == 401
    assert c.get("/v1/me", headers=auth("cpk_nope_nope")).status_code == 401
    assert c.get("/v1/me", headers=auth("garbage")).status_code == 401
    assert c.get("/v1/me", headers={"X-API-Key": k["a"]}).json()["merchant_id"] == k["ma"]
    assert c.get("/v1/me", headers=auth(k["admin"])).json()["admin"] is True
    assert c.get("/v1/me").headers["www-authenticate"] == "Bearer"


def test_keys_are_stored_hashed_and_revocation_works(world):
    env, c, k = world
    with env.sf() as s:
        assert all(k["a"] not in (row.key_hash + row.prefix) for row in s.query(ApiKey))
    created = c.post("/v1/api-keys", json={"name": "tmp", "merchant_id": k["ma"]}, headers=auth(k["admin"])).json()
    assert c.get("/v1/me", headers=auth(created["key"])).status_code == 200
    assert c.delete(f"/v1/api-keys/{created['id']}", headers=auth(k["admin"])).json()["revoked"] is True
    assert c.get("/v1/me", headers=auth(created["key"])).status_code == 401
    me = c.get("/v1/me", headers=auth(k["admin"])).json()["api_key_id"]
    assert c.delete(f"/v1/api-keys/{me}", headers=auth(k["admin"])).status_code == 409      # not your own key


def test_admin_only_endpoints_reject_merchant_keys(world):
    env, c, k = world
    for method, url, body in (("post", "/v1/merchants", {"name": "x"}), ("post", "/v1/api-keys", {"name": "x"}),
                              ("patch", f"/v1/merchants/{k['ma']}", {"name": "y"}),
                              ("post", "/v1/admin/c2b/register-urls", None)):
        r = getattr(c, method)(url, headers=auth(k["a"]), **({"json": body} if body is not None else {}))
        assert r.status_code == 403, url


def test_disabled_merchant_cannot_use_its_key(world):
    env, c, k = world
    assert c.patch(f"/v1/merchants/{k['ma']}", json={"active": False}, headers=auth(k["admin"])).status_code == 200
    assert c.get("/v1/me", headers=auth(k["a"])).status_code == 403


def test_merchant_crud_validation(world):
    env, c, k = world
    h = auth(k["admin"])
    ok = c.post("/v1/merchants", json={"name": "C", "external_id": "ext-1", "payout_type": "paybill",
                                       "payout_number": "600111", "fee_fraction": 0.03}, headers=h)
    assert ok.status_code == 201 and ok.json()["external_id"] == "ext-1"
    assert c.post("/v1/merchants", json={"name": "D", "external_id": "ext-1"}, headers=h).status_code == 409
    assert c.post("/v1/merchants", json={"name": "E", "payout_type": "till"}, headers=h).status_code == 422
    assert c.post("/v1/merchants", json={"name": "E", "payout_type": "till", "payout_number": "abc"}, headers=h).status_code == 422
    assert c.post("/v1/merchants", json={"name": "E", "fee_fraction": 0.9}, headers=h).status_code == 422
    assert c.get(f"/v1/merchants/{k['ma']}", headers=auth(k["a"])).status_code == 200
    assert c.get(f"/v1/merchants/{k['mb']}", headers=auth(k["a"])).status_code == 404       # other tenant


# ── tenant isolation ─────────────────────────────────────────────────────────
def test_merchants_cannot_see_or_touch_each_others_payments(world):
    env, c, k = world
    pid = pay(c, k["a"]).json()["id"]
    assert c.get(f"/v1/payments/{pid}", headers=auth(k["a"])).status_code == 200
    assert c.get(f"/v1/payments/{pid}", headers=auth(k["b"])).status_code == 404
    assert c.post(f"/v1/payments/{pid}/reverse", headers=auth(k["b"])).status_code == 404
    assert c.get(f"/v1/payments/{pid}", headers=auth(k["admin"])).status_code == 200
    pay(c, k["b"], phone="0722000111")
    assert [p["merchant_id"] for p in c.get("/v1/payments", headers=auth(k["a"])).json()["data"]] == [k["ma"]]
    assert len(c.get("/v1/payments", headers=auth(k["admin"])).json()["data"]) == 2
    assert len(c.get(f"/v1/payments?merchant_id={k['mb']}", headers=auth(k["admin"])).json()["data"]) == 1


def test_merchant_id_scoping_rules(world):
    env, c, k = world
    assert pay(c, k["a"], merchant_id=k["mb"]).status_code == 403            # can't act for another merchant
    assert pay(c, k["a"], merchant_id=k["ma"]).status_code == 201            # naming yourself is fine
    assert pay(c, k["admin"]).status_code == 400                             # admin must say which merchant
    assert pay(c, k["admin"], merchant_id=999).status_code == 404
    assert pay(c, k["admin"], merchant_id=k["mb"], phone="0722000111").status_code == 201


# ── payments ─────────────────────────────────────────────────────────────────
def test_create_payment_shape_and_validation(world):
    env, c, k = world
    r = pay(c, k["a"], reference="ORD-7")
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "pending" and body["reference"] == "ORD-7" and body["phone"] == "25471***78" and body["amount"] == 100
    assert env.gw.stk == [("254712345678", 100, "ORD-7")]
    assert pay(c, k["a"], phone="123").status_code == 400
    assert "valid Kenyan" in pay(c, k["a"], phone="123").json()["detail"]
    for bad in (0, -5, 10.5, 250001, "abc"):
        assert pay(c, k["a"], amount=bad).status_code == 422, bad


def test_phone_throttle_returns_429(world):
    env, c, k = world
    for _ in range(3):
        assert pay(c, k["a"]).status_code == 201
    assert pay(c, k["a"]).status_code == 429


def test_idempotency_key_prevents_a_second_push(world):
    env, c, k = world
    h = {**auth(k["a"]), "Idempotency-Key": "order-1"}
    first = c.post("/v1/payments", json={"phone": "0712345678", "amount": 100}, headers=h)
    again = c.post("/v1/payments", json={"phone": "0712345678", "amount": 100}, headers=h)
    assert first.status_code == again.status_code == 201 and again.json() == first.json()
    assert again.headers["idempotent-replayed"] == "true" and "idempotent-replayed" not in first.headers
    assert len(env.gw.stk) == 1
    changed = c.post("/v1/payments", json={"phone": "0712345678", "amount": 999}, headers=h)
    assert changed.status_code == 422 and len(env.gw.stk) == 1
    other_tenant = c.post("/v1/payments", json={"phone": "0722000111", "amount": 100},
                          headers={**auth(k["b"]), "Idempotency-Key": "order-1"})
    assert other_tenant.status_code == 201 and len(env.gw.stk) == 2         # keys are per API key


def test_a_rejected_push_frees_the_idempotency_key_but_an_unknown_outcome_keeps_it(world):
    env, c, k = world
    h = {**auth(k["a"]), "Idempotency-Key": "retry-me"}
    env.gw.stk_result = None                                                 # Safaricom rejects
    assert c.post("/v1/payments", json={"phone": "0712345678", "amount": 100}, headers=h).status_code == 502
    env.gw.stk_result = {"CheckoutRequestID": "ws_CO_ok"}
    assert c.post("/v1/payments", json={"phone": "0712345678", "amount": 100}, headers=h).status_code == 201

    h2 = {**auth(k["a"]), "Idempotency-Key": "maybe-sent"}
    env.gw.stk_result = {"_unknown": True, "reason": "network"}               # may have been sent
    first = c.post("/v1/payments", json={"phone": "0722000111", "amount": 100}, headers=h2)
    pushes = len(env.gw.stk)
    env.gw.stk_result = {"CheckoutRequestID": "ws_CO_ok2"}
    again = c.post("/v1/payments", json={"phone": "0722000111", "amount": 100}, headers=h2)
    assert first.status_code == again.status_code == 503 and again.json()["payment_id"] == first.json()["payment_id"]
    assert len(env.gw.stk) == pushes                                         # the retry did NOT push again


def test_list_filters_and_pagination(world):
    env, c, k = world
    for i in range(4):
        pay(c, k["a"], phone=f"07100000{i:02d}", reference=f"R{i}")
    h = auth(k["a"])
    page = c.get("/v1/payments?limit=3", headers=h).json()
    assert len(page["data"]) == 3 and page["next_before_id"] == page["data"][-1]["id"]
    rest = c.get(f"/v1/payments?limit=3&before_id={page['next_before_id']}", headers=h).json()
    assert len(rest["data"]) == 1 and rest["next_before_id"] is None
    assert [p["reference"] for p in c.get("/v1/payments?reference=R2", headers=h).json()["data"]] == ["R2"]
    assert c.get("/v1/payments?status=SUCCESS", headers=h).json()["data"] == []


def test_end_to_end_payment_callback_payout_and_webhook(world):
    env, c, k = world
    wh = c.post("/v1/webhook-endpoints", json={"url": "http://127.0.0.1:9/hook", "events": ["payment.succeeded"]},
                headers=auth(k["b"])).json()
    pid = pay(c, k["b"], amount=1000, reference="ORD-1").json()["id"]
    assert c.post(f"/callback/stk/{SECRET}", json=stk_callback_body("ws_CO_mock", 1000, receipt="RCPX")).status_code == 200
    got = c.get(f"/v1/payments/{pid}", headers=auth(k["b"])).json()
    assert (got["status"], got["receipt"]) == ("SUCCESS", "RCPX")
    with env.sf() as s:
        d = s.query(Disbursement).one()
        assert (d.destination_number, d.gross_amount, d.fee_amount, d.net_amount) == ("666222", 1000, 50, 950)   # B's own 5 % fee
        ev = s.query(WebhookEvent).one()
        assert ev.event_type == "payment.succeeded" and ev.endpoint_id == wh["id"]
    assert len(env.gw.b2b) == 1
    # merchant A has no endpoint, so it got nothing
    assert c.get("/v1/webhook-events", headers=auth(k["a"])).json()["data"] == []


def test_callback_routes_enforce_the_secret(world):
    env, c, k = world
    assert c.post("/callback/stk/wrong", json={}).status_code == 404
    assert c.post(f"/callback/c2b-confirmation/{SECRET}", json={}).status_code == 404       # C2B disabled by default


def test_callback_ip_allow_list_applies_to_the_service():
    e = make_env(callback_allowed_ips={"203.0.113.9"})
    c = TestClient(e.app)
    assert c.post(f"/callback/stk/{SECRET}", json={}).status_code == 404


# ── reversals ────────────────────────────────────────────────────────────────
def test_reversal_flow_and_refusal_when_paid_out(world):
    env, c, k = world
    pid = pay(c, k["a"]).json()["id"]
    c.post(f"/callback/stk/{SECRET}", json=stk_callback_body("ws_CO_mock", 100, receipt="RCPR"))
    r = c.post(f"/v1/payments/{pid}/reverse", headers=auth(k["a"]))
    assert r.status_code == 409 and "payout" in r.json()["detail"]                          # merchant payout is in flight
    assert not env.gw.reversals


def test_reversal_success_path_without_payouts():
    e = make_env(payouts=False)
    a = add_merchant(e, till=None)
    key, c = add_key(e, a), TestClient(e.app)
    pid = c.post("/v1/payments", json={"phone": "0712345678", "amount": 100}, headers=auth(key)).json()["id"]
    c.post(f"/callback/stk/{SECRET}", json=stk_callback_body("ws_CO_mock", 100, receipt="RCPR"))
    r = c.post(f"/v1/payments/{pid}/reverse", json={"reason": "Duplicate"}, headers=auth(key))
    assert r.status_code == 202 and r.json()["payment"]["status"] == "reversing" and e.gw.reversals == [("RCPR", 100)]
    from cognospay_engine import Reversal
    with e.sf() as s:
        orig = s.query(Reversal).one().originator_conversation_id
    c.post(f"/callback/reversal/{SECRET}", json=result_body("AG_REV_1", 0, "REVR", originator_id=orig))
    assert c.get(f"/v1/payments/{pid}", headers=auth(key)).json()["status"] == "REVERSED"
    assert c.post(f"/v1/payments/{pid}/reverse", headers=auth(key)).status_code == 202       # idempotent
    assert len(e.gw.reversals) == 1


# ── links ────────────────────────────────────────────────────────────────────
def test_payment_links_public_checkout(world):
    env, c, k = world
    link = c.post("/v1/links", json={"amount": 500, "description": "Order 5"}, headers=auth(k["a"])).json()
    info = c.get(f"/v1/public/links/{link['link_id']}").json()
    assert info == {"link_id": link["link_id"], "amount": 500, "description": "Order 5", "expires_at": info["expires_at"]}
    assert "merchant_id" not in info and "token" not in info
    r = c.post(f"/v1/public/links/{link['link_id']}/pay", json={"phone": "0712345678"})
    assert r.status_code == 202 and set(r.json()) == {"payment_id", "status"}
    assert env.gw.stk[0][1] == 500
    assert c.post(f"/v1/public/links/{link['link_id']}/pay", json={"phone": "0722000111"}).status_code == 410
    assert c.get("/v1/public/links/nope").status_code == 404
    assert c.post("/v1/links", json={"amount": 5}, headers=auth(k["admin"])).status_code == 400


# ── B2C payouts ──────────────────────────────────────────────────────────────
def test_b2c_is_admin_only_by_default(world):
    env, c, k = world
    body = {"phone": "0712345678", "amount": 500, "idempotency_key": "W-1"}
    assert c.post("/v1/payouts", json=body, headers=auth(k["a"])).status_code == 403
    assert not env.gw.b2c_calls


def test_b2c_admin_flow_idempotency_and_result(world):
    env, c, k = world
    h = auth(k["admin"])
    body = {"merchant_id": k["ma"], "phone": "0712345678", "amount": 500, "idempotency_key": "W-1"}
    first = c.post("/v1/payouts", json=body, headers=h)
    again = c.post("/v1/payouts", json=body, headers=h)
    assert (first.status_code, again.status_code) == (201, 200) and again.headers["idempotent-replayed"] == "true"
    assert first.json()["id"] == again.json()["id"] and len(env.gw.b2c_calls) == 1 and first.json()["phone"] == "25471***78"
    assert c.post("/v1/payouts", json={**body, "amount": 501}, headers=h).status_code == 409
    assert c.post("/v1/payouts", json={k_: v for k_, v in body.items() if k_ != "idempotency_key"}, headers=h).status_code == 400
    assert c.post("/v1/payouts", json={k_: v for k_, v in body.items() if k_ != "idempotency_key"},
                  headers={**h, "Idempotency-Key": "W-2"}).status_code == 201
    with env.sf() as s:
        orig = s.query(B2CPayout).filter_by(idempotency_key="W-1").one().originator_conversation_id
    c.post(f"/callback/b2c/{SECRET}", json=result_body("AG_B2C_1", 0, "B2CRCP", originator_id=orig))
    got = c.get(f"/v1/payouts/{first.json()['id']}", headers=h).json()
    assert (got["status"], got["receipt"]) == ("sent", "B2CRCP")
    assert c.get(f"/v1/payouts/{first.json()['id']}", headers=auth(k["a"])).json()["id"] == got["id"]    # owner may read
    assert c.get(f"/v1/payouts/{first.json()['id']}", headers=auth(k["b"])).status_code == 404


def test_b2c_retry_rules(world):
    env, c, k = world
    h = auth(k["admin"])
    env.gw.b2c_no_answer = True
    p = c.post("/v1/payouts", json={"merchant_id": k["ma"], "phone": "0712345678", "amount": 500, "idempotency_key": "T"}, headers=h).json()
    assert p["status"] == "failed" and p["result_desc"] == "api_error"
    assert c.post(f"/v1/payouts/{p['id']}/retry", headers=h).status_code == 409           # ambiguous
    env.gw.b2c_no_answer = False
    r = c.post(f"/v1/payouts/{p['id']}/retry", json={"allow_ambiguous": True}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "pending"
    assert c.post(f"/v1/payouts/{p['id']}/retry", headers=auth(k["a"])).status_code == 403


def test_merchant_b2c_can_be_enabled():
    e = make_env(merchant_b2c=True)
    a = add_merchant(e)
    key, c = add_key(e, a), TestClient(e.app)
    r = c.post("/v1/payouts", json={"phone": "0712345678", "amount": 500, "idempotency_key": "M1"}, headers=auth(key))
    assert r.status_code == 201 and r.json()["merchant_id"] == a


# ── C2B in service mode ──────────────────────────────────────────────────────
def test_c2b_disabled_by_default_and_register_is_refused(world):
    env, c, k = world
    assert c.post("/v1/admin/c2b/register-urls", headers=auth(k["admin"])).status_code == 409


def test_c2b_enabled_maps_account_numbers_to_merchants():
    from cognospay_engine.testing import c2b_confirmation_body
    e = make_env(c2b=True)
    a = add_merchant(e)
    admin, c = add_key(e), TestClient(e.app)
    assert c.post("/v1/admin/c2b/register-urls", headers=auth(admin)).json()["ResponseCode"] == "0"
    assert c.post(f"/callback/c2b-confirmation/{SECRET}", json=c2b_confirmation_body("C1", 300, f"{a}-INV-9")).status_code == 200
    assert c.post(f"/callback/c2b-confirmation/{SECRET}", json=c2b_confirmation_body("C2", 50, "nobody")).status_code == 200
    with e.sf() as s:
        got = {p.mpesa_receipt: p.merchant_id for p in s.query(Payment)}
    assert got == {"C1": a, "C2": None}
    assert not e.gw.b2b                                                                      # never auto-paid out


def test_health_and_openapi(world):
    env, c, k = world
    assert c.get("/healthz").json() == {"status": "ok"} and c.get("/readyz").json() == {"status": "ready"}
    spec = c.get("/openapi.json").json()
    assert {"/v1/payments", "/v1/payouts", "/v1/webhook-endpoints", "/v1/payments/{payment_id}/reverse"} <= set(spec["paths"])
    assert b2b_result_body                                                                    # helper import stays used
