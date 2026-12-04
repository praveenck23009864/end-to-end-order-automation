"""Monitor one authenticated AllConnect automation run."""
import json
import re
import time
from urllib.parse import quote

from sensitive_data import get_api_token

API_WS_URL = "ws://127.0.0.1:8000/ws/runs/{}"


def display_event(event, output=print):
    from run_journal import EVENTS, STAGES
    from sensitive_data import SAFE_STAGES
    kind = event.get('type')
    if kind not in EVENTS | {'snapshot'}:
        return
    stage = event.get('stage')
    if stage not in SAFE_STAGES:
        return
    case = event.get('case_id') or 'unknown'
    output(f"{event['timestamp'] if 'timestamp' in event else event['started_at']} | "
           f"Run {event['run_id']} | Case {case} | {kind.replace('_', ' ')} | "
           f"Stage {event['stage_number']}/{len(STAGES)} {stage} | {event['percent']}% | "
           f"{event['status']} | authorization {event['authorization']}")
    if kind in {'snapshot', 'started', 'step_verified', 'result'}:
        output('Completed: ' + ', '.join(event['completed']))
        output('Pending: ' + ', '.join(event['pending']))
        output(f"Started {event['started_at']} | Duration {event['duration_seconds']}s")
    if kind == 'popup_detected' and event.get('action'):
        output('Detected popup: ' + event['action'])
    elif kind == 'navigation_options' and event.get('action'):
        output('Available controls:\n' + event['action'])
    elif kind == 'button_selected' and event.get('action'):
        output('Operator selected option ' + event['action'])
    elif kind == 'button_clicked' and event.get('action'):
        output('Clicked confirmed control: ' + event['action'])
    elif event.get('action'):
        output('Executing ' + event['action'])
    if event.get('error_code'):
        output(f"Classification: {event['error_code']}")
    if event.get('cancellation_reason'):
        output(f"Stop reason: {event['cancellation_reason']} | Submission {event['submission_state']}")


def monitor_run(run_id, token, *, connector=None, output=print, sleep=time.sleep, max_retries=None):
    if connector is None:
        import websocket
        connector = websocket.create_connection
    url = API_WS_URL.format(quote(run_id, safe=""))
    cursor = 0
    retry = 0
    delay = 1
    while max_retries is None or retry <= max_retries:
        connection = None
        try:
            connection = connector(f"{url}?after={cursor}", header=[f"Authorization: Bearer {token}"], timeout=30)
            output("Connected to run monitor.")
            while True:
                message = connection.recv()
                if message is None or message == "":
                    raise ConnectionError("Run event stream disconnected.")
                try:
                    event = json.loads(message)
                except (TypeError, json.JSONDecodeError):
                    output("Ignored malformed run event.")
                    continue
                if isinstance(event, dict):
                    if event.get('type') == 'snapshot':
                        latest = event['latest_id']
                        if latest <= cursor:
                            display_event(event, output)
                            if event['stopped']:
                                return
                        continue
                    if type(event.get('id')) is not int or event['id'] <= cursor:
                        continue
                    display_event(event, output)
                    cursor = event['id']
                    retry, delay = 0, 1
                    if event['stopped'] and event['type'] in {'result','recovery_verified'} and cursor >= latest:
                        return
        except KeyboardInterrupt:
            output("Monitor disconnected.")
            return
        except Exception as error:
            if getattr(error, 'status_code', None) in {401, 403, 404}:
                output('Run monitor access denied. Check the local credential and run ID.')
                return
            retry += 1
            if max_retries is not None and retry > max_retries:
                output("Run monitor could not reconnect. Check the local API and run ID.")
                return
            output(f"Connection lost; reconnecting in {delay} second(s).")
            sleep(delay)
            delay = min(delay * 2, 10)
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass


def main():
    import sys
    run_id = sys.argv[1] if len(sys.argv) == 2 else input("Run ID: ").strip()
    if not run_id or len(run_id) > 64 or not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
        print("Invalid Run ID.")
        return
    try:
        token = get_api_token()
        monitor_run(run_id, token)
    except KeyboardInterrupt:
        print("Monitor disconnected.")
    except Exception:
        print("Could not load the protected API token or connect to the local API.")


if __name__ == "__main__":
    main()
