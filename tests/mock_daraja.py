"""A tiny fake Safaricom that speaks real HTTP, so the DarajaClient and the service can be tested end to end."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class MockDaraja:
    def __init__(self):
        self.requests = []           # (path, payload) of every POST
        self.oauth_calls = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path.startswith("/oauth/v1/generate"):
                    outer.oauth_calls += 1
                    return self._send(200, {"access_token": "mock-token", "expires_in": "3599"})
                self._send(404, {})

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if self.headers.get("Authorization") != "Bearer mock-token":
                    return self._send(401, {"errorCode": "404.001.03", "errorMessage": "Invalid Access Token"})
                n = len(outer.requests) + 1
                outer.requests.append((self.path, payload))
                if self.path.endswith("/stkpush/v1/processrequest"):
                    return self._send(200, {"MerchantRequestID": f"m{n}", "CheckoutRequestID": f"ws_CO_e2e_{n}",
                                            "ResponseCode": "0", "ResponseDescription": "Success. Request accepted"})
                if self.path.endswith("/stkpushquery/v1/query"):
                    return self._send(200, {"ResponseCode": "0", "ResultCode": "0", "ResultDesc": "ok"})
                if self.path.endswith(("/b2b/v1/paymentrequest", "/b2c/v1/paymentrequest", "/reversal/v1/request")):
                    return self._send(200, {"ConversationID": f"AG_e2e_{n}",
                                            "OriginatorConversationID": payload.get("OriginatorConversationID", f"o{n}"),
                                            "ResponseCode": "0", "ResponseDescription": "Accept the service request successfully."})
                self._send(404, {"errorMessage": "unknown path"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def last(self, suffix):
        return next((p for path, p in reversed(self.requests) if path.endswith(suffix)), None)

    def close(self):
        self.server.shutdown()
