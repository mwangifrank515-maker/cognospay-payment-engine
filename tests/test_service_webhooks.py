import json
import shutil
import subprocess
from datetime import timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient
from service_helpers import SECRET, add_key, add_merchant, auth, make_env

from cognospay_engine import Payment
from cognospay_engine.clock import utcnow
from cognospay_engine.service import security
from cognospay_engine.service.models import WebhookEndpoint, WebhookEvent
from cognospay_engine.service.webhooks import BACKOFF_SECONDS, MAX_ATTEMPTS, backfill_recent, deliver_due, emit
from cognospay_engine.service.worker import run_once
from cognospay_engine.testing import stk_callback_body


class FakeHttp:
    def __init__(self, status=200, raises=None):
        self.status, self.raises, self.calls = status, raises, []

    def post(self, url, data=None, timeout=None, allow_redirects=None, headers=None):
        self.calls.append(SimpleNamespace(url=url, data=data, headers=headers, allow_redirects=allow_redirects))
        if self.raises:
            raise self.raises
        return SimpleNamespace(status_code=self.status)


@pytest.fixture()
def setup(env):
    a, b = add_merchant(env, "A"), add_merchant(env, "B", "666222")
    keys = {"admin": add_key(env), "a": add_key(env, a), "b": add_key(env, b), "ma": a, "mb": b}
    return env, TestClient(env.app), keys


def register(c, key, url="http://127.0.0.1:9/hook", events=None, **kw):
    body = {"url": url, **({"events": events} if events is not None else {}), **kw}
    return c.post("/v1/webhook-endpoints", json=body, headers=auth(key))


def events(env):
    with env.sf() as s:
        return s.query(WebhookEvent).order_by(WebhookEvent.id).execution_options(populate_existing=True).all()


# ── registration ─────────────────────────────────────────────────────────────
def test_secret_is_shown_once_and_never_listed(setup):
    env, c, k = setup
    r = register(c, k["a"]).json()
    assert r["secret"].startswith("whsec_") and r["events"] == ["*"]
    listed = c.get("/v1/webhook-endpoints", headers=auth(k["a"])).json()["data"]
    assert len(listed) == 1 and "secret" not in listed[0]


def test_registration_validation_and_scoping(setup):
    env, c, k = setup
    assert register(c, k["a"], events=["nope"]).status_code == 422
    assert register(c, k["a"], events=[]).status_code == 422
    assert register(c, k["a"], merchant_id=k["mb"]).status_code == 403
    assert register(c, k["admin"], merchant_id=999).status_code == 404
    assert register(c, k["admin"]).status_code == 201                                     # admin: all merchants
    assert c.get("/v1/webhook-endpoints", headers=auth(k["b"])).json()["data"] == []      # B sees only its own
    mine = register(c, k["b"]).json()["id"]
    assert c.delete(f"/v1/webhook-endpoints/{mine}", headers=auth(k["a"])).status_code == 404
    assert c.delete(f"/v1/webhook-endpoints/{mine}", headers=auth(k["b"])).json()["active"] is False


@pytest.mark.parametrize("url", ["https://127.0.0.1/h", "https://localhost/h", "https://10.0.0.5/h", "https://192.168.1.1/h",
                                 "https://169.254.169.254/latest/meta-data", "https://[::1]/h", "http://8.8.8.8/h",
                                 "ftp://8.8.8.8/h", "https://user:pw@8.8.8.8/h", "not a url", ""])
def test_ssrf_and_bad_urls_are_refused_with_default_settings(url):
    e = make_env(allow_private_webhooks=False, allow_insecure_webhooks=False)
    k = add_key(e)
    r = register(TestClient(e.app), k, url=url)
    assert r.status_code == 422 and "Invalid webhook URL" in r.json()["detail"]


def test_a_public_https_url_is_accepted_with_default_settings():
    e = make_env(allow_private_webhooks=False, allow_insecure_webhooks=False)
    assert register(TestClient(e.app), add_key(e), url="https://8.8.8.8/hook").status_code == 201


def test_ssrf_is_rechecked_at_delivery_time(setup):
    """A host that resolved to a public address at registration may resolve to an internal one later."""
    env, c, k = setup
    register(c, k["a"], url="https://8.8.8.8/hook")
    with env.sf() as s:
        emit(s, "payment.succeeded", 1, {"x": 1}, k["ma"])
        strict = SimpleNamespace(allow_insecure_webhooks=False, allow_private_webhooks=False, webhook_timeout=5)
        s.query(WebhookEndpoint).update({"url": "https://10.0.0.5/hook"})
        s.commit()
        http = FakeHttp()
        out = deliver_due(s, settings=strict, http=http)
    assert out == {"delivered": 0, "retried": 1, "dead": 0} and not http.calls
    assert "blocked" in events(env)[0].last_error


# ── emission ─────────────────────────────────────────────────────────────────
def test_emit_is_idempotent_and_routes_by_merchant_and_event_type(setup):
    env, c, k = setup
    register(c, k["a"], events=["payment.succeeded"])
    register(c, k["b"])
    register(c, k["admin"], events=["payment.succeeded", "alert.raised"])
    with env.sf() as s:
        assert emit(s, "payment.succeeded", 7, {"id": 7}, k["ma"]) == 2          # A's endpoint + the admin one, not B's
        assert emit(s, "payment.succeeded", 7, {"id": 7}, k["ma"]) == 0          # same object again: nothing new
        assert emit(s, "payment.failed", 7, {"id": 7}, k["ma"]) == 0             # A and admin didn't subscribe
        assert emit(s, "alert.raised", "x", {"subject": "s"}, None) == 1         # alerts: admin endpoints only
    assert sorted(e.endpoint_id for e in events(env)) == [1, 3, 3]


def test_engine_hooks_emit_events_and_backfill_fills_gaps(setup):
    env, c, k = setup
    register(c, k["a"])
    pid = c.post("/v1/payments", json={"phone": "0712345678", "amount": 100}, headers=auth(k["a"])).json()["id"]
    c.post(f"/callback/stk/{SECRET}", json=stk_callback_body("ws_CO_mock", 100))
    assert [e.event_type for e in events(env)] == ["payment.succeeded"]
    payload = json.loads(events(env)[0].payload)
    assert payload["type"] == "payment.succeeded" and payload["data"]["id"] == pid and payload["data"]["status"] == "SUCCESS"
    assert payload["id"].startswith("evt_") and payload["data"]["phone"] == "25471***78"
    with env.sf() as s:                                  # simulate a crash that lost the event
        s.query(WebhookEvent).delete()
        s.commit()
        assert backfill_recent(s) == 1
        assert backfill_recent(s) == 0                   # and it is idempotent
    assert [e.event_type for e in events(env)] == ["payment.succeeded"]


def test_failed_payments_emit_payment_failed(setup):
    env, c, k = setup
    register(c, k["a"], events=["payment.failed"])
    c.post("/v1/payments", json={"phone": "0712345678", "amount": 100}, headers=auth(k["a"]))
    c.post(f"/callback/stk/{SECRET}", json=stk_callback_body("ws_CO_mock", 1))         # wrong amount
    assert [e.event_type for e in events(env)] == ["payment.failed"]


def test_alert_hook_emits_alert_raised_to_admin_endpoints_only(setup):
    env, c, k = setup
    register(c, k["a"])
    register(c, k["admin"])
    env.eng.alert("Something needs a human", "details")
    assert [(e.event_type, e.endpoint_id) for e in events(env)] == [("alert.raised", 2)]


# ── delivery ─────────────────────────────────────────────────────────────────
def test_delivery_signs_the_raw_body_and_marks_delivered(setup):
    env, c, k = setup
    secret = register(c, k["a"]).json()["secret"]
    with env.sf() as s:
        emit(s, "payment.succeeded", 1, {"id": 1}, k["ma"])
        http = FakeHttp()
        assert deliver_due(s, settings=env.settings, http=http) == {"delivered": 1, "retried": 0, "dead": 0}
    call = http.calls[0]
    assert call.allow_redirects is False and call.headers["Content-Type"] == "application/json"
    assert call.headers["Cognos-Event-Type"] == "payment.succeeded" and call.headers["Cognos-Event-Id"].startswith("evt_")
    assert security.verify_signature(secret, call.headers["Cognos-Signature"], call.data)
    assert not security.verify_signature(secret, call.headers["Cognos-Signature"], call.data + b" ")
    assert not security.verify_signature("whsec_wrong", call.headers["Cognos-Signature"], call.data)
    ev = events(env)[0]
    assert ev.status == "delivered" and ev.attempts == 1 and ev.delivered_at is not None
    with env.sf() as s:
        assert deliver_due(s, settings=env.settings, http=FakeHttp()) == {"delivered": 0, "retried": 0, "dead": 0}


def test_failures_back_off_then_go_dead_and_can_be_retried(setup):
    env, c, k = setup
    register(c, k["a"])
    with env.sf() as s:
        emit(s, "payment.succeeded", 1, {"id": 1}, k["ma"])
        now, http = utcnow(), FakeHttp(status=500)
        for attempt in range(1, MAX_ATTEMPTS):
            assert deliver_due(s, settings=env.settings, now=now, http=http)["retried"] == 1
            ev = events(env)[0]
            assert ev.attempts == attempt and ev.last_error == "HTTP 500"
            assert ev.next_attempt_at == now + timedelta(seconds=BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)])
            assert deliver_due(s, settings=env.settings, now=now, http=http) == {"delivered": 0, "retried": 0, "dead": 0}   # not due yet
            now = ev.next_attempt_at + timedelta(seconds=1)
        assert deliver_due(s, settings=env.settings, now=now, http=http)["dead"] == 1
    ev = events(env)[0]
    assert ev.status == "dead" and ev.attempts == MAX_ATTEMPTS
    assert c.post(f"/v1/webhook-events/{ev.public_id}/retry", headers=auth(k["b"])).status_code == 404
    assert c.post(f"/v1/webhook-events/{ev.public_id}/retry", headers=auth(k["a"])).json()["status"] == "pending"
    with env.sf() as s:
        assert deliver_due(s, settings=env.settings, http=FakeHttp())["delivered"] == 1


@pytest.mark.parametrize("status,ok", [(200, True), (204, True), (299, True), (301, False), (400, False), (404, False), (503, False)])
def test_only_2xx_counts_as_delivered(setup, status, ok):
    env, c, k = setup
    register(c, k["a"])
    with env.sf() as s:
        emit(s, "payment.succeeded", 1, {}, k["ma"])
        assert deliver_due(s, settings=env.settings, http=FakeHttp(status=status))["delivered"] == int(ok)


def test_network_errors_are_retried_without_leaking_details(setup):
    env, c, k = setup
    register(c, k["a"])
    with env.sf() as s:
        emit(s, "payment.succeeded", 1, {}, k["ma"])
        deliver_due(s, settings=env.settings, http=FakeHttp(raises=ConnectionError("secret-host.internal refused")))
    assert events(env)[0].last_error == "ConnectionError" and events(env)[0].status == "pending"


def test_a_disabled_endpoint_kills_its_pending_events(setup):
    env, c, k = setup
    ep = register(c, k["a"]).json()["id"]
    with env.sf() as s:
        emit(s, "payment.succeeded", 1, {}, k["ma"])
    c.delete(f"/v1/webhook-endpoints/{ep}", headers=auth(k["a"]))
    with env.sf() as s:
        assert deliver_due(s, settings=env.settings, http=FakeHttp())["dead"] == 1
    assert events(env)[0].last_error == "endpoint_inactive"


def test_two_workers_never_deliver_the_same_event_twice(setup):
    env, c, k = setup
    register(c, k["a"])
    with env.sf() as s:
        emit(s, "payment.succeeded", 1, {}, k["ma"])
    http1, http2 = FakeHttp(), FakeHttp()

    class Slow(FakeHttp):                       # worker 1 is mid-delivery when worker 2 starts
        def post(self, *a, **kw):
            with env.sf() as other:
                deliver_due(other, settings=env.settings, http=http2)
            return super().post(*a, **kw)
    slow = Slow()
    with env.sf() as s:
        assert deliver_due(s, settings=env.settings, http=slow)["delivered"] == 1
    assert len(slow.calls) == 1 and not http2.calls and not http1.calls


def test_worker_run_once_reconciles_and_delivers(setup):
    env, c, k = setup
    register(c, k["a"])
    c.post("/v1/payments", json={"phone": "0712345678", "amount": 100}, headers=auth(k["a"]))
    c.post(f"/callback/stk/{SECRET}", json=stk_callback_body("ws_CO_mock", 100))
    http = FakeHttp()
    out = run_once(env.eng, env.sf, env.settings, http=http)
    assert out["webhooks"]["delivered"] == 1 and "needs_attention" in out["reconcile"]
    with env.sf() as s:
        assert s.query(Payment).count() == 1


def test_idempotency_records_are_purged_by_the_worker(setup):
    env, c, k = setup
    c.post("/v1/payments", json={"phone": "0712345678", "amount": 100}, headers={**auth(k["a"]), "Idempotency-Key": "old"})
    from cognospay_engine.service.models import IdempotencyRecord
    with env.sf() as s:
        s.query(IdempotencyRecord).update({"created_at": utcnow() - timedelta(hours=72)})
        s.commit()
    run_once(env.eng, env.sf, env.settings, http=FakeHttp())
    with env.sf() as s:
        assert s.query(IdempotencyRecord).count() == 0


# ── a receiver that is NOT Python ────────────────────────────────────────────
NODE_VERIFY = """
const crypto = require('crypto');
function verify(secret, header, rawBody, toleranceSec = 300) {
  const parts = Object.fromEntries(header.split(',').map(p => p.split('=')));
  if (!parts.t || !parts.v1) return false;
  if (Math.abs(Date.now() / 1000 - Number(parts.t)) > toleranceSec) return false;
  const expected = crypto.createHmac('sha256', secret).update(parts.t + '.').update(rawBody).digest('hex');
  const a = Buffer.from(expected), b = Buffer.from(parts.v1);
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}
const [secret, header, body] = process.argv.slice(2);
console.log(verify(secret, header, Buffer.from(body)));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_node_receiver_verifies_our_signature(tmp_path):
    script = tmp_path / "verify.js"
    script.write_text(NODE_VERIFY)
    body = json.dumps({"id": "evt_1", "type": "payment.succeeded", "data": {"note": "naïve ✓"}}, separators=(",", ":"))
    header = security.signature_header("whsec_test", body.encode())

    def node(secret, hdr, b):
        return subprocess.run(["node", str(script), secret, hdr, b], capture_output=True, text=True, timeout=20).stdout.strip()
    assert node("whsec_test", header, body) == "true"
    assert node("whsec_test", header, body + " ") == "false"
    assert node("whsec_other", header, body) == "false"
    assert node("whsec_test", security.signature_header("whsec_test", body.encode(), timestamp=1000), body) == "false"   # too old


def test_signature_verification_rejects_stale_malformed_and_tampered_input():
    body = b'{"id":"evt_1"}'
    hdr = security.signature_header("whsec_k", body, timestamp=1_000_000)
    assert security.verify_signature("whsec_k", hdr, body, now=1_000_100)                      # within tolerance
    assert not security.verify_signature("whsec_k", hdr, body, now=1_000_000 + 301)             # replayed too late
    assert not security.verify_signature("whsec_k", hdr, body, now=1_000_000 - 301)             # from the future
    assert security.verify_signature("whsec_k", hdr, body, tolerance=1000, now=1_000_500)
    for bad in ("", "garbage", "t=abc,v1=00", "v1=00", "t=1000000", None):
        assert not security.verify_signature("whsec_k", bad, body, now=1_000_000)
