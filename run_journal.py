"""Transactional, metadata-only progress history shared by workers and monitors."""
from datetime import datetime
import json
import os
import re

import database as db


STAGES = (
    'filling Basic Information', 'confirming matched address', 'qualifying New / Transfer',
    'checking provider availability', 'selecting internet offer', 'selecting checkout products',
    'setting Broadband Labels', 'selecting equipment', 'qualifying Account Holder',
    'Step 3 installation and payment', 'Authorization and Submit Order', 'Submit Order', 'Place Order',
)
EVENTS = {
    'recovery_verified', 'browser_step', 'started', 'stage_started', 'step_verified', 'validation_error', 'expected_scenario_error',
    'user_input_required', 'waiting_for_confirmation', 'manual_intervention_required',
    'correction_applied', 'resumed', 'network_error', 'server_error', 'authorization_reviewed',
    'authorization_approved', 'cancellation_requested', 'stopped', 'result', 'progress',
    'popup_detected', 'navigation_options', 'button_selected', 'button_clicked', 'navigation_verified', 'navigation_failed',
}


def snapshot(con, row, stamp):
    run_id = row['id']
    completed = [r[0] for r in con.execute(
        "SELECT stage FROM run_journal WHERE run_id=? AND kind='step_verified' ORDER BY id", (run_id,))]
    case = json.loads(row['order_snapshot']).get('Test Case ID', '')
    end = row['finished_at'] or row['stopped_at'] or stamp
    succeeded = row['status'] == 'installation_completed' and row['submission_state'] == 'confirmed'
    percent = 100 * len(completed) // len(STAGES)
    stage = row['stage'] if row['stage'] in db.SAFE_STAGES else 'legacy stage omitted'
    return dict(run_id=run_id, case_id=case if isinstance(case, str) and re.fullmatch(r'[MAPICKTS]\d{1,2}', case) else None,
                started_at=row['started_at'], stage=stage, stage_number=STAGES.index(stage)+1 if stage in STAGES else
                (len(STAGES) if succeeded else 0), total_stages=len(STAGES), status=row['status'],
                submission_state=row['submission_state'], completed=completed, pending=[s for s in STAGES if s not in completed],
                percent=percent if succeeded else min(99, percent), error_code=row['error_code'],
                authorization=row['authorization'], cancellation_reason=row['cancel_reason'],
                stopped=bool(row['stopped_at'] or row['finished_at']),
                duration_seconds=max(0, round((datetime.fromisoformat(end)-datetime.fromisoformat(row['started_at'])).total_seconds(), 2)))


BROWSER_STEPS = {'click', 'fill', 'check', 'uncheck', 'selectOption', 'press', 'type', 'goto', 'tap'}


def append(con, run_id, kind, action=None):
    navigation_events = {'popup_detected', 'navigation_options', 'button_selected', 'button_clicked', 'navigation_failed'}
    invalid_action = action is not None and (
        not isinstance(action, str) or len(action) > 500
        or (kind == 'browser_step' and action not in BROWSER_STEPS)
        or (kind in EVENTS - navigation_events - {'browser_step'} and action is not None)
    )
    if kind not in EVENTS or invalid_action:
        raise ValueError('Unknown progress event.')
    row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
    if row is None:
        raise db.Missing('Run not found.')
    if kind == 'step_verified':
        if row['cancel_reason'] or row['status'] != 'running':
            raise db.Conflict('Stage completion interrupted.')
        count = con.execute("SELECT count(*) FROM run_journal WHERE run_id=? AND kind='step_verified'", (run_id,)).fetchone()[0]
        if count >= len(STAGES) or row['stage'] != STAGES[count]:
            raise db.Conflict('Stage completion out of sequence.')
        if row['stage'] == 'Authorization and Submit Order':
            con.execute("UPDATE runs SET authorization='reviewed' WHERE id=?", (run_id,))
            append(con, run_id, 'authorization_reviewed')
            row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
    cursor = con.execute('INSERT INTO run_journal(run_id,kind,stage,notify) VALUES(?,?,?,?)',
                         (run_id, kind, row['stage'], int(bool(os.getenv('ALLCONNECT_WEBHOOK_URL') and os.getenv('ALLCONNECT_WEBHOOK_SECRET')))))
    stamp = db.now()
    event = dict(snapshot(con, row, stamp), id=cursor.lastrowid, type=kind, timestamp=stamp)
    if action:
        event['action'] = action
    con.execute('UPDATE run_journal SET event=? WHERE id=?', (json.dumps(event), cursor.lastrowid))
    return event


def emit(run_id, kind, action=None):
    with db.connection() as con:
        con.execute('BEGIN IMMEDIATE')
        return append(con, run_id, kind, action)


def history(run_id, after):
    with db.connection() as con:
        return [json.loads(r[0]) for r in con.execute(
            'SELECT event FROM run_journal WHERE run_id=? AND id>? ORDER BY id LIMIT 128', (run_id, after))]


def current(run_id):
    with db.connection() as con:
        con.execute('BEGIN')
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise db.Missing('Run not found.')
        last = con.execute('SELECT max(id) FROM run_journal WHERE run_id=?', (run_id,)).fetchone()[0] or 0
        return dict(snapshot(con, row, db.now()), type='snapshot', latest_id=last)
