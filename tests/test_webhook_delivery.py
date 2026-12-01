import hashlib
import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import webhook_delivery


def _public_dns(*args, **kwargs):
    return [(None, None, None, None, ("8.8.8.8", 443))]


def test_webhook_signs_minimal_event(monkeypatch):
    captured = {}
    class Response:
        status = 204
        def __enter__(self): return self
        def __exit__(self, *args): pass
    def fake_open(request, timeout):
        captured["body"] = request.data
        captured["signature"] = request.headers["X-allconnect-signature"]
        captured["timeout"] = timeout
        return Response()
    monkeypatch.setenv("ALLCONNECT_WEBHOOK_URL", "https://hooks.example.com/event")
    monkeypatch.setenv("ALLCONNECT_WEBHOOK_SECRET", "local-secret")
    monkeypatch.setattr(webhook_delivery, "urlopen", fake_open)
    monkeypatch.setattr(webhook_delivery.socket, "getaddrinfo", _public_dns)
    assert webhook_delivery.send_run_event("run.completed", "run-1", "installation_completed", "ORD123")
    event = json.loads(captured["body"])
    assert event["provider_order_id"] == "ORD123"
    assert captured["signature"] == "sha256=" + hmac.new(b"local-secret", captured["body"], hashlib.sha256).hexdigest()
    assert captured["timeout"] == 4
    assert "ssn" not in captured["body"].decode().lower()


def test_webhook_disabled_by_default(monkeypatch):
    monkeypatch.delenv("ALLCONNECT_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("ALLCONNECT_WEBHOOK_SECRET", raising=False)
    assert webhook_delivery.send_run_event("run.failed", "run-2", "failed") is False


def test_delivery_failure_is_bounded_and_nonfatal(monkeypatch):
    calls = []
    monkeypatch.setenv("ALLCONNECT_WEBHOOK_URL", "https://hooks.example.com/event")
    monkeypatch.setenv("ALLCONNECT_WEBHOOK_SECRET", "local-secret")
    monkeypatch.setattr(webhook_delivery, "urlopen", lambda *args, **kwargs: calls.append(1) or (_ for _ in ()).throw(OSError("offline")))
    monkeypatch.setattr(webhook_delivery.socket, "getaddrinfo", _public_dns)
    monkeypatch.setattr(webhook_delivery.time, "sleep", lambda _: None)
    assert webhook_delivery.send_run_event("run.failed", "run-2", "failed") is False
    assert len(calls) == 3


def test_signed_webhook_roundtrip_to_local_mock_receiver(monkeypatch):
    received = []
    secret = "mock-receiver-secret"
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
            received.append((json.loads(body), self.headers.get("X-Allconnect-Signature") == expected))
            self.send_response(204)
            self.end_headers()
        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    monkeypatch.setattr(webhook_delivery, "_destination", lambda: (f"http://127.0.0.1:{server.server_port}/event", secret))
    try:
        assert webhook_delivery.send_run_event("run.completed", "synthetic-run", "installation_completed", "SYNTH-ORDER-1")
    finally:
        server.shutdown()
        worker.join(timeout=2)
        server.server_close()
    payload, valid_signature = received[0]
    assert valid_signature
    assert payload["id"] and payload["provider_order_id"] == "SYNTH-ORDER-1"
    assert not any(key in json.dumps(payload).casefold() for key in ("ssn", "dob", "card", "jwe", "credential"))
