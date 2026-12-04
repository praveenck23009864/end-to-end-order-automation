"""Operator prompts live only in this foreground CLI, never the API worker."""
import time
import api_client
from error_recovery import validate


def attend(run_id, *, reader=None, output=print, sleep=time.sleep):
    from sensitive_input import _read_masked
    private_reader = reader or _read_masked
    reader = reader or input
    stopping = False
    output('Monitoring operator requests. Private corrections must be made directly in Chromium.')
    while True:
        request = None
        try:
            request = None if stopping else api_client.get_intervention(run_id)
            if request:
                output(f"Paused at {request['stage']} | {request['classification']}")
                output(request['message'])
                if request.get('expected_outcome'):
                    output('Expected scenario observation preserved separately from recovery.')
                if request.get('screenshot'):
                    output('Sanitized local screenshot: reports/' + request['screenshot'])
                read_value = private_reader if request.get('field') else reader
                value = read_value('Correction/response (STOP or CANCEL stops automation): ').strip()
                if value.upper() in {'C', 'STOP', 'CANCEL'}:
                    stopping = True
                    api_client.cancel_run(run_id, 'stop' if value.upper() == 'STOP' else 'cancel')
                    continue
                if request.get('field'):
                    try:
                        value = validate(request['field'], value)
                    except ValueError as error:
                        output(str(error))
                        continue
                approval = reader('Confirm this correction/response? Type YES, STOP or CANCEL: ').strip().upper()
                if approval != 'YES':
                    stopping = True
                    api_client.cancel_run(run_id, 'stop' if approval == 'STOP' else 'cancel')
                    continue
                api_client.submit_correction(run_id, request['id'], value=value, confirmed=True)
            run = api_client.get_run(run_id)
            if run['status'] != 'running' or run.get('stopped_at'):
                output(f"Run stopped/completed at {run['stage']}. Classification: {run.get('error_code') or 'none'}.")
                if run.get('submission_state') in {'ambiguous', 'unknown'}:
                    output('Verify persisted simulator status and use recover_stale_runs.py; never resubmit blindly.')
                return
            sleep(.5)
        except (EOFError, KeyboardInterrupt) as error:
            stopping = True
            try:
                api_client.cancel_run(run_id, 'interrupt' if isinstance(error, KeyboardInterrupt) else 'input_closed')
            except api_client.ApiError:
                output('Cancellation could not be confirmed. Inspect the run in the local API.')
                return
            output('Stop requested. Waiting for the worker to confirm.')
        except api_client.ApiError:
            output('Local API connection lost. No action was retried. Inspect the run before reconnecting.')
            return


if __name__ == '__main__':
    import sys
    if len(sys.argv) != 2:
        raise SystemExit('Usage: python recovery_cli.py RUN_ID')
    attend(sys.argv[1])
