"""Optional signed, bounded webhook notifications."""
import hashlib
import hmac
import ipaddress
import json
import os
import socket
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4


def _destination():
    endpoint = os.environ.get("ALLCONNECT_WEBHOOK_URL", "").strip()
    secret = os.environ.get("ALLCONNECT_WEBHOOK_SECRET", "")
    if not endpoint or not secret:
        return None
    parsed = urlparse(endpoint)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Webhook destination must be an approved HTTPS URL.")
    try:
        address = ipaddress.ip_address(parsed.hostname)
        if not address.is_global:
            raise ValueError("Webhook destination must use a public HTTPS host.")
    except ValueError as error:
        if str(error).startswith("Webhook destination"):
            raise
        try:
            resolved = {ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)}
        except OSError:
            raise ValueError("Webhook destination could not be validated.") from None
        if not resolved or any(not address.is_global for address in resolved):
            raise ValueError("Webhook destination must resolve only to public IP addresses.")
    return endpoint, secret


def send_run_event(event_type, run_id, status, provider_order_id=None):
    """Send only minimal completion/failure metadata; never block the workflow."""
    try:
        destination = _destination()
        if destination is None:
            return False
        endpoint, secret = destination
        body = json.dumps({"id": str(uuid4()), "type": event_type, "run_id": str(run_id),
                           "status": status, "provider_order_id": provider_order_id},
                          separators=(",", ":")).encode()
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        request = Request(endpoint, data=body, headers={
            "Content-Type": "application/json", "X-Allconnect-Signature": f"sha256={signature}"
        }, method="POST")
        for attempt in range(3):
            try:
                with urlopen(request, timeout=4) as response:
                    return 200 <= response.status < 300
            except Exception:
                if attempt < 2:
                    time.sleep(0.25 * (attempt + 1))
    except Exception as error:
        print(f"Webhook delivery failed ({type(error).__name__}).", flush=True)
    return False
