"""Optional signed, bounded webhook notifications."""
import hashlib
import hmac
import ipaddress
import json
import os
import socket
import time
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


urlopen = build_opener(NoRedirect()).open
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


def _deliver(payload):
    """Send only minimal completion/failure metadata; never block the workflow."""
    try:
        destination = _destination()
        if destination is None:
            return False
        endpoint, secret = destination
        body = json.dumps(payload, separators=(',', ':')).encode()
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

def send_run_event(event_type, run_id, status, provider_order_id=None):
    return _deliver(dict(id=str(uuid4()), type=event_type, run_id=run_id, status=status,
                         provider_order_id=provider_order_id))


def deliver_next():
    """Lease one committed event. A restarted dispatcher reuses its delivery ID."""
    import database as db
    with db.connection() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT id,event,lease_until FROM run_journal WHERE notify=1 ORDER BY id LIMIT 1').fetchone()
        if not row or row['lease_until'] > time.time():
            return False
        con.execute('UPDATE run_journal SET lease_until=? WHERE id=?', (time.time()+120, row['id']))
    event = json.loads(row['event'])
    kind = event['type']
    if kind == 'result':
        kind = {'installation_completed':'run.completed', 'failed':'run.failed',
                'CANCELLED_BY_USER':'run.cancelled'}.get(event['status'], 'run.stopped')
    elif kind in {'manual_intervention_required', 'validation_error'}:
        kind = 'automation.recovery'
    else:
        kind = 'run.' + kind
    payload = dict(event, id=f"{event['run_id']}-{event['id']}", type=kind, event_type=event['type'])
    if kind == 'run.completed':
        confirmation = db.get_order_confirmation(event['run_id'])
        payload['provider_order_id'] = confirmation['provider_order_id'] if confirmation else None
    delivered = _deliver(payload)
    with db.connection() as con:
        con.execute('UPDATE run_journal SET notify=? WHERE id=?', (0 if delivered else -1, row['id']))
    return True


def dispatch(stop):
    while not stop.is_set():
        try:
            if deliver_next():
                continue
        except Exception:
            pass
        stop.wait(.5)
