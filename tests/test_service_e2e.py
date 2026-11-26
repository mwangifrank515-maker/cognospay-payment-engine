"""The real thing: the service started through its own CLI under uvicorn, talking real HTTP to a mock Daraja,
delivering signed webhooks to a real receiver, with the worker run as a separate process."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")
requests = pytest.importorskip("requests")
from mock_daraja import MockDaraja

from cognospay_engine.service import security

SECRET = "e2e-callback-secret-e2e-callback"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Receiver:
    """A merchant's webhook endpoint."""

    def __init__(self, secret_holder):
        self.got, outer = [], self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                ok = security.verify_signature(secret_holder["secret"], self.headers.get("Cognos-Signature", ""), body)
                outer.got.append((ok, json.loads(body), dict(self.headers)))
                self.send_response(200 if ok else 400)
                self.send_header("Content-Length", "0")
                self.end_headers()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/hook"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture()
def stack(tmp_path):
    daraja, port = MockDaraja(), free_port()
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{tmp_path}/e2e.db", "MPESA_BASE_URL": daraja.url,
           "MPESA_CONSUMER_KEY": "k", "MPESA_CONSUMER_SECRET": "s", "MPESA_PASSKEY": "pk", "MPESA_SHORTCODE": "600638",
           "MPESA_CALLBACK_BASE_URL": f"http://127.0.0.1:{port}", "MPESA_CALLBACK_SECRET": SECRET,
           "MPESA_INITIATOR_NAME": "api", "MPESA_SECURITY_CREDENTIAL": "cred",
           "SERVICE_ALLOW_PRIVATE_WEBHOOKS": "1", "SERVICE_ALLOW_INSECURE_WEBHOOKS": "1"}

    def cli(*args):
        r = subprocess.run([sys.executable, "-c", "import sys; from cognospay_engine.cli import main; sys.exit(main(sys.argv[1:]))",
                            "service", *args], env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return r.stdout

    cli("init-db")
    merchant_id = int(cli("create-merchant", "--name", "Acme Ltd", "--till", "555111", "--fee", "0.02").split(":")[1])
    admin_key = cli("create-key", "--name", "root", "--admin").strip().splitlines()[-1]
    server = subprocess.Popen([sys.executable, "-c", f"from cognospay_engine.cli import main; main(['service','serve','--host','127.0.0.1','--port','{port}'])"],
                              env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if requests.get(f"{base}/healthz", timeout=1).ok:
                break
        except requests.RequestException:
            time.sleep(0.15)
    else:
        server.kill()
        pytest.fail("service did not start: " + server.stderr.read().decode()[-1500:])
    yield type("Stack", (), {"base": base, "daraja": daraja, "cli": staticmethod(cli), "merchant_id": merchant_id,
                             "h": {"Authorization": f"Bearer {admin_key}"}})
    server.terminate()
    server.wait(timeout=10)
    daraja.close()


def test_whole_flow_over_real_http(stack):
    secret_holder = {}
    rx = Receiver(secret_holder)
    api, h = stack.base, stack.h

    # 1. a merchant registers for webhooks
    ep = requests.post(f"{api}/v1/webhook-endpoints", headers=h, timeout=10,
                       json={"url": rx.url, "events": ["payment.succeeded"], "merchant_id": stack.merchant_id})
    assert ep.status_code == 201, ep.text
    secret_holder["secret"] = ep.json()["secret"]

    # 2. start a payment: the service must authenticate to (mock) Daraja and push
    pay = requests.post(f"{api}/v1/payments", headers={**h, "Idempotency-Key": "e2e-1"}, timeout=10,
                        json={"merchant_id": stack.merchant_id, "phone": "0712345678", "amount": 1000, "reference": "ORD-1"})
    assert pay.status_code == 201, pay.text
    pid = pay.json()["id"]
    push = stack.daraja.last("/stkpush/v1/processrequest")
    assert push["Amount"] == 1000 and push["PhoneNumber"] == "254712345678" and push["AccountReference"] == "ORD-1"
    assert push["CallBackURL"] == f"{api}/callback/stk/{SECRET}"            # the URL Safaricom will call
    assert stack.daraja.oauth_calls == 1

    # replaying the same request must not push again
    again = requests.post(f"{api}/v1/payments", headers={**h, "Idempotency-Key": "e2e-1"}, timeout=10,
                          json={"merchant_id": stack.merchant_id, "phone": "0712345678", "amount": 1000, "reference": "ORD-1"})
    assert again.json()["id"] == pid and again.headers["Idempotent-Replayed"] == "true"
    assert sum(1 for p, _ in stack.daraja.requests if p.endswith("/processrequest")) == 1

    # 3. Safaricom calls back (we play Safaricom, to the exact URL it was given)
    cb = {"Body": {"stkCallback": {"CheckoutRequestID": "ws_CO_e2e_1", "ResultCode": 0, "ResultDesc": "ok",
                                   "CallbackMetadata": {"Item": [{"Name": "Amount", "Value": 1000},
                                                                 {"Name": "MpesaReceiptNumber", "Value": "E2ERCP1"}]}}}}
    assert requests.post(push["CallBackURL"], json=cb, timeout=10).json() == {"ResultCode": 0, "ResultDesc": "Accepted"}
    assert requests.post(f"{api}/callback/stk/wrong-secret", json=cb, timeout=10).status_code == 404
    got = requests.get(f"{api}/v1/payments/{pid}", headers=h, timeout=10).json()
    assert (got["status"], got["receipt"], got["reference"]) == ("SUCCESS", "E2ERCP1", "ORD-1")

    # 4. the engine verified with Safaricom and paid the merchant: gross 1000 - 2 % fee = 980 to the till
    assert stack.daraja.last("/stkpushquery/v1/query") is not None
    b2b = stack.daraja.last("/b2b/v1/paymentrequest")
    assert b2b["Amount"] == 980 and b2b["PartyB"] == "555111" and b2b["CommandID"] == "BusinessBuyGoods"
    assert b2b["ResultURL"] == f"{api}/callback/b2b/{SECRET}"

    # 5. a SEPARATE worker process delivers the signed webhook
    assert rx.got == []
    stack.cli("worker", "--once")
    assert len(rx.got) == 1
    ok, payload, headers = rx.got[0]
    assert ok is True                                                       # signature verified over the raw body
    assert payload["type"] == "payment.succeeded" and payload["data"]["id"] == pid
    assert payload["data"]["reference"] == "ORD-1" and payload["data"]["status"] == "SUCCESS"
    assert headers["Cognos-Event-Id"] == payload["id"]
    stack.cli("worker", "--once")
    assert len(rx.got) == 1                                                 # delivered once, not again

    # 6. the delivery log shows it
    log = requests.get(f"{api}/v1/webhook-events", headers=h, timeout=10).json()["data"]
    assert [(e["type"], e["status"]) for e in log] == [("payment.succeeded", "delivered")]

    # 7. Safaricom reports the payout result
    conv = "AG_e2e_" + str(len(stack.daraja.requests))
    res = {"Result": {"ResultCode": 0, "ConversationID": conv, "ResultDesc": "ok", "TransactionID": "B2BE2E"}}
    assert requests.post(b2b["ResultURL"], json=res, timeout=10).status_code == 200


def test_b2c_and_reversal_hit_the_right_daraja_endpoints(stack):
    api, h = stack.base, stack.h
    r = requests.post(f"{api}/v1/payouts", headers=h, timeout=10, json={
        "merchant_id": stack.merchant_id, "phone": "0712345678", "amount": 500, "idempotency_key": "W-9"})
    assert r.status_code == 201 and r.json()["status"] == "pending", r.text
    b2c = stack.daraja.last("/b2c/v1/paymentrequest")
    assert b2c["PartyB"] == "254712345678" and b2c["Amount"] == 500 and b2c["CommandID"] == "BusinessPayment"
    assert b2c["ResultURL"] == f"{api}/callback/b2c/{SECRET}" and b2c["OriginatorConversationID"]
    result = {"Result": {"ResultCode": 0, "ConversationID": "AG_e2e_x", "OriginatorConversationID": b2c["OriginatorConversationID"],
                         "ResultDesc": "ok", "TransactionID": "B2CE2E"}}
    assert requests.post(b2c["ResultURL"], json=result, timeout=10).status_code == 200
    assert requests.get(f"{api}/v1/payouts/{r.json()['id']}", headers=h, timeout=10).json()["status"] == "sent"


NODE_CLIENT = """
// Create a payment and read it back with nothing but Node's built-in fetch.
const [base, key, merchantId] = process.argv.slice(2);
(async () => {
  const headers = { Authorization: `Bearer ${key}`, 'Content-Type': 'application/json', 'Idempotency-Key': 'node-order-1' };
  const create = await fetch(`${base}/v1/payments`, { method: 'POST', headers,
    body: JSON.stringify({ merchant_id: Number(merchantId), phone: '0712345678', amount: 250, reference: 'NODE-1' }) });
  const payment = await create.json();
  const read = await fetch(`${base}/v1/payments/${payment.id}`, { headers });
  console.log(JSON.stringify({ created: create.status, status: (await read.json()).status, id: payment.id }));
})();
"""


import shutil


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_node_client_can_use_the_api(stack, tmp_path):
    script = tmp_path / "client.js"
    script.write_text(NODE_CLIENT)
    key = stack.h["Authorization"].split()[1]
    out = subprocess.run(["node", str(script), stack.base, key, str(stack.merchant_id)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {"created": 201, "status": "pending", "id": json.loads(out.stdout)["id"]}
    assert stack.daraja.last("/stkpush/v1/processrequest")["Amount"] == 250
