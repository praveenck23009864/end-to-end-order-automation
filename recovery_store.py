"""Durable, authenticated-API recovery mailboxes; values encrypted at rest."""
import json
from uuid import uuid4

import database as db
from sensitive_data import _cipher

CLASSES = {
    'USER_CORRECTABLE_ERROR', 'MANUAL_INTERVENTION_REQUIRED', 'EXPECTED_SCENARIO_ERROR',
    'NETWORK_ERROR', 'SERVER_ERROR', 'BROWSER_DISCONNECTED', 'AMBIGUOUS_SUBMISSION',
    'UNEXPECTED_ERROR',
}


def create_schema(con):
    con.executescript('''
    CREATE TABLE IF NOT EXISTS recovery_requests (
        id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
        stage TEXT NOT NULL, classification TEXT NOT NULL, field TEXT,
        message TEXT NOT NULL, screenshot TEXT, expected_outcome TEXT,
        status TEXT NOT NULL, response TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE UNIQUE INDEX IF NOT EXISTS one_pending_recovery ON recovery_requests(run_id)
        WHERE status='pending';
    CREATE TABLE IF NOT EXISTS recovery_audit (
        id INTEGER PRIMARY KEY, request_id TEXT NOT NULL REFERENCES recovery_requests(id),
        outcome TEXT NOT NULL, correction TEXT, recorded_at TEXT NOT NULL
    );
    ''')


def seal(value):
    return _cipher().encrypt(json.dumps(value).encode()).decode()


def unseal(value):
    return json.loads(_cipher().decrypt(value.encode()))


def create(run_id, stage, classification, field, message, screenshot=None, expected=False):
    if stage not in db.SAFE_STAGES or classification not in CLASSES:
        raise ValueError('Invalid recovery metadata.')
    db.get_run(run_id)
    key, stamp = uuid4().hex, db.now()
    with db.connection() as con:
        con.execute('BEGIN IMMEDIATE')
        if con.execute("SELECT 1 FROM runs WHERE id=? AND status='running'", (run_id,)).fetchone() is None:
            raise db.Conflict('Recovery requires an active run.')
        try:
            con.execute('INSERT INTO recovery_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                        (key, run_id, stage, classification, field, message[:1500], screenshot,
                         'detected' if expected else None, 'pending', None, stamp, stamp))
        except Exception as error:
            import sqlite3
            if isinstance(error, sqlite3.IntegrityError):
                raise db.Conflict('An operator request is already pending.') from None
            raise
    return key


def get(run_id, request_id=None):
    with db.connection() as con:
        if request_id:
            row = con.execute('SELECT * FROM recovery_requests WHERE run_id=? AND id=?',
                              (run_id, request_id)).fetchone()
        else:
            row = con.execute("SELECT * FROM recovery_requests WHERE run_id=? AND status='pending' ORDER BY created_at LIMIT 1",
                              (run_id,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    result.pop('response')
    return result


def respond(run_id, request_id, value=None, *, confirmed=False, cancel=False):
    if not cancel and (confirmed is not True or not isinstance(value, str) or len(value) > 1000):
        raise ValueError('An explicit confirmation and bounded response are required.')
    encrypted = None if cancel else seal(value)
    with db.connection() as con:
        con.execute('BEGIN IMMEDIATE')
        run = con.execute('SELECT status,submission_state,cancel_reason,stopped_at FROM runs WHERE id=?', (run_id,)).fetchone()
        if not run or run['status'] != 'running' or run['cancel_reason'] or run['stopped_at']:
            raise db.Conflict('Run is no longer active.')
        row = con.execute("SELECT * FROM recovery_requests WHERE run_id=? AND id=? AND status='pending'",
                          (run_id, request_id)).fetchone()
        if row is None:
            raise db.Conflict('Operator request is no longer pending.')
        if not cancel and not row['field'] and value.strip().upper() not in {'', 'YES', 'NO', 'DONE', 'MANUAL', 'REFRESH', 'C', 'CANCEL', 'Q', 'QUIT'}:
            if not value.isdecimal() or not 1 <= int(value) <= 50:
                raise ValueError('Use a listed option, YES, NO or DONE. Correct private input only in Chromium.')
        # Generic acknowledgements never release a submission guard.
        if run['submission_state'] in {'attempting', 'placing', 'ambiguous', 'unknown', 'confirmed'} and not cancel:
            raise db.Conflict('Verify simulator submission status through stale-run recovery first.')
        status = 'cancelled' if cancel else 'confirmed'
        con.execute('UPDATE recovery_requests SET status=?,response=?,updated_at=? WHERE id=?',
                    (status, encrypted, db.now(), request_id))
        con.execute('INSERT INTO recovery_audit(request_id,outcome,recorded_at) VALUES(?,?,?)',
                    (request_id, status, db.now()))


def response(run_id, request_id):
    with db.connection() as con:
        row = con.execute('SELECT status,response FROM recovery_requests WHERE run_id=? AND id=?',
                          (run_id, request_id)).fetchone()
    if row is None:
        raise db.Missing('Operator request not found.')
    return row['status'], unseal(row['response']) if row['response'] else None


def finish(request_id, outcome, correction=None):
    if outcome not in {'applied', 'verified', 'failed', 'cancelled', 'stopped'}:
        raise ValueError('Invalid recovery outcome.')
    encrypted = seal(correction) if correction is not None else None
    with db.connection() as con:
        con.execute('UPDATE recovery_requests SET status=?,updated_at=? WHERE id=?',
                    (outcome, db.now(), request_id))
        con.execute('INSERT INTO recovery_audit(request_id,outcome,correction,recorded_at) VALUES(?,?,?,?)',
                    (request_id, outcome, encrypted, db.now()))


def history(run_id):
    db.get_run(run_id)
    with db.connection() as con:
        # Never return encrypted responses/correction values over the ordinary API.
        return [dict(r) for r in con.execute('''SELECT r.id,r.stage,r.classification,r.field,
            r.expected_outcome,a.outcome,a.recorded_at FROM recovery_requests r
            JOIN recovery_audit a ON a.request_id=r.id WHERE r.run_id=? ORDER BY a.id''', (run_id,))]
