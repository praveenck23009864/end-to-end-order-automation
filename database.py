"""SQLite storage for local simulator orders and independent run history."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import json
import sqlite3
import re
import run_journal as journal
from decimal import Decimal, InvalidOperation
from sensitive_data import assert_non_sensitive_order, SAFE_STAGES, SENSITIVE_ORDER_KEYS

# Allow the fixed workflow labels used by run_from_api.py.
SAFE_STAGES = SAFE_STAGES | {"Submit Order", "Place Order"}

DB_PATH = (Path(__file__).resolve().parent / 'allconnect_demo.db').resolve()
TERMINAL = {'installation_completed', 'failed', 'cancelled', 'CANCELLED_BY_USER'}
ERROR_CODES = {'automation_error', 'api_unavailable', 'interrupted', 'startup_error', 'manual_recovery'}
ERROR_CODES |= {'USER_CORRECTABLE_ERROR', 'MANUAL_INTERVENTION_REQUIRED', 'EXPECTED_SCENARIO_ERROR',
                'NETWORK_ERROR', 'SERVER_ERROR', 'BROWSER_DISCONNECTED', 'AMBIGUOUS_SUBMISSION', 'UNEXPECTED_ERROR'}
STALE_RUN_AFTER_SECONDS = 15 * 60
WORKER_HEARTBEAT_SECONDS = 10
WORKER_HEARTBEAT_TIMEOUT_SECONDS = 45

class Conflict(ValueError):
    pass

class Missing(ValueError):
    pass

def now():
    return datetime.now(timezone.utc).isoformat()

@contextmanager
def connection():
    # Pin API reads and writes to the project's declared database so an
    # inherited ALLCONNECT_DB setting cannot silently select a stale copy.
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')
    try:
        with con:
            yield con
    finally:
        con.close()

def migrate_run_control(con):
    # SQLite requires a transactional table rebuild to expand an existing CHECK.
    con.commit()
    con.execute('PRAGMA foreign_keys=OFF')
    try:
        con.execute('BEGIN IMMEDIATE')
        sql = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='runs'").fetchone()[0]
        if 'CANCELLED_BY_USER' not in sql and 'CHECK' in sql.upper():
            updated, count = re.subn(r"('cancelled'\s*)\)", r"\1,'CANCELLED_BY_USER')", sql, count=1)
            if count != 1:
                raise RuntimeError('Unrecognized runs status constraint.')
            indexes = con.execute("SELECT sql FROM sqlite_master WHERE tbl_name='runs' AND type IN ('index','trigger') AND sql IS NOT NULL").fetchall()
            con.execute(re.sub(r'(?i)CREATE TABLE\s+"?runs"?', 'CREATE TABLE runs_migration', updated, count=1))
            con.execute('INSERT INTO runs_migration SELECT * FROM runs')
            con.execute('DROP TABLE runs')
            con.execute('ALTER TABLE runs_migration RENAME TO runs')
            for item in indexes:
                con.execute(item[0])
        columns = {row['name'] for row in con.execute('PRAGMA table_info(runs)')}
        for name, definition in [('cancel_reason', 'TEXT'), ('stopped_at', 'TEXT'),
                                 ('cancel_verified', 'INTEGER NOT NULL DEFAULT 0'),
                                 ('authorization', "TEXT NOT NULL DEFAULT 'pending'")]:
            if name not in columns:
                con.execute(f'ALTER TABLE runs ADD COLUMN {name} {definition}')
        con.execute("""CREATE TABLE IF NOT EXISTS run_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL REFERENCES runs(id),
            kind TEXT NOT NULL, stage TEXT NOT NULL, event TEXT, notify INTEGER NOT NULL DEFAULT 0,
            lease_until REAL NOT NULL DEFAULT 0)""")
        con.execute('CREATE INDEX IF NOT EXISTS journal_by_run ON run_journal(run_id,id)')
        if con.execute('PRAGMA foreign_key_check').fetchone():
            raise Conflict('Run migration failed foreign key verification.')
        con.commit()
    finally:
        con.rollback()
        con.execute('PRAGMA foreign_keys=ON')


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connection() as con:
        con.execute('PRAGMA journal_mode=WAL')
        con.executescript('''
        CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY, payload TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL REFERENCES orders(id),
            status TEXT NOT NULL CHECK(status IN ('running','installation_completed','failed','cancelled','CANCELLED_BY_USER')),
            stage TEXT NOT NULL, error_code TEXT,
            started_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            finished_at TEXT, order_snapshot TEXT NOT NULL,
            final_order_submitted INTEGER NOT NULL DEFAULT 0,
            submission_state TEXT NOT NULL DEFAULT 'not_attempted'
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_run_per_order
            ON runs(order_id) WHERE status='running';
        CREATE TABLE IF NOT EXISTS sensitive_replay (
            jti_hash TEXT PRIMARY KEY,
            expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS run_workers (
            run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
            worker_id TEXT NOT NULL,
            worker_pid INTEGER NOT NULL,
            heartbeat_at TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
        );
        CREATE TABLE IF NOT EXISTS order_confirmations (
            run_id TEXT PRIMARY KEY REFERENCES runs(id),
            provider_order_id TEXT NOT NULL,
            plan TEXT NOT NULL,
            screenshot_path TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS plan_replacements (
            run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
            original_provider TEXT NOT NULL, original_provider_id TEXT NOT NULL,
            original_plan TEXT NOT NULL, original_price TEXT NOT NULL,
            selected_provider TEXT NOT NULL, selected_provider_id TEXT NOT NULL,
            selected_plan TEXT NOT NULL, selected_price TEXT NOT NULL,
            differences TEXT NOT NULL, confirmed_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS provider_observations (
            run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
            case_id TEXT NOT NULL CHECK(case_id='A3'),
            expected_status TEXT NOT NULL CHECK(expected_status IN ('PASS','FAIL')),
            observed_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS demo_order_sources (
            order_id TEXT PRIMARY KEY REFERENCES orders(id),
            source_id TEXT NOT NULL REFERENCES orders(id),
            verified_runs TEXT NOT NULL
        );
        ''')
        # Safe additive migration for databases created before submission tracking.
        columns = {row['name'] for row in con.execute('PRAGMA table_info(runs)')}
        if 'final_order_submitted' not in columns:
            con.execute(
                'ALTER TABLE runs ADD COLUMN final_order_submitted INTEGER NOT NULL DEFAULT 0'
            )
        if 'submission_state' not in columns:
            con.execute(
                "ALTER TABLE runs ADD COLUMN submission_state TEXT NOT NULL DEFAULT 'not_attempted'"
            )
        from recovery_store import create_schema
        create_schema(con)
        migrate_run_control(con)

def import_orders(orders, update=False):
    added = skipped = updated = 0
    with connection() as con:
        con.execute('BEGIN IMMEDIATE')
        for key, payload in orders.items():
            assert_non_sensitive_order(payload, key)
            existing = con.execute('SELECT id FROM orders WHERE id=?', (key,)).fetchone()
            stamp = now()
            if existing:
                if not update:
                    skipped += 1
                    continue
                if con.execute("SELECT id FROM runs WHERE order_id=? AND status='running'", (key,)).fetchone():
                    raise Conflict('Cannot update an order while its automation run is active.')
                con.execute('UPDATE orders SET payload=?,updated_at=? WHERE id=?',
                            (json.dumps(payload), stamp, key))
                updated += 1
            else:
                con.execute('INSERT INTO orders VALUES (?,?,?,?)',
                            (key, json.dumps(payload), stamp, stamp))
                added += 1
    return {'added': added, 'updated': updated, 'skipped': skipped}

def _check_demo_history(con, source_id, verified):
    rows = con.execute('''SELECT r.* FROM runs r WHERE r.order_id=? OR r.order_id IN
        (SELECT order_id FROM demo_order_sources WHERE source_id=?)''', (source_id, source_id)).fetchall()
    for row in rows:
        if row['status'] == 'running':
            raise Conflict('An active run exists for this test case. Stop and resolve it before retesting.')
        if row['status'] == 'CANCELLED_BY_USER' and not row['cancel_verified']:
            raise Conflict('Verify the stopped run and simulator outcome through recovery before restarting.')
        state = row['submission_state']
        unresolved = (state not in ('not_attempted', 'not_submitted', 'confirmed') or
                      (row['status'] == 'installation_completed' and state == 'not_attempted'
                       and not row['final_order_submitted']))
        if unresolved and row['id'] not in verified:
            raise Conflict('A previous submission outcome is unresolved. Verify the simulator outcome before retesting.')

def create_demo_order(key, payload, source_id, verified):
    if os.environ.get('ALLCONNECT_AUTHORIZED_DEMO') != '1':
        raise Conflict('Fresh orders require explicitly authorized demo mode in the API process.')
    if not isinstance(verified, dict) or any(v not in ('submitted', 'not_submitted') for v in verified.values()):
        raise ValueError('Provide verified simulator outcomes.')
    assert_non_sensitive_order(payload, key)
    with connection() as con:
        con.execute('BEGIN IMMEDIATE')
        source = con.execute('SELECT payload FROM orders WHERE id=?', (source_id,)).fetchone()
        if not source or not str(source_id).isdigit() or not 1 <= int(source_id) <= 66:
            raise Conflict('Fresh orders require an original test case.')
        original = json.loads(source['payload'])
        expected = dict(original, **{'Customer ID': key, 'Call ID': payload.get('Call ID')})
        if payload != expected:
            raise Conflict('Fresh order must preserve the original test case payload.')
        call_id = payload.get('Call ID')
        if not isinstance(call_id, str) or len(call_id) != 10 or not call_id.isascii() or not call_id.isdigit():
            raise ValueError('Call ID must contain 10 digits.')
        for row in con.execute('SELECT payload FROM orders'):
            if json.loads(row['payload']).get('Call ID') == call_id:
                raise Conflict('Call ID already exists.')
        _check_demo_history(con, source_id, verified)
        stamp = now()
        con.execute('INSERT INTO orders VALUES (?,?,?,?)', (key, json.dumps(payload), stamp, stamp))
        con.execute('INSERT INTO demo_order_sources VALUES (?,?,?)', (key, source_id, json.dumps(verified)))

def get_order(key):
    with connection() as con:
        row = con.execute('SELECT * FROM orders WHERE id=?', (key,)).fetchone()
    if row is None:
        raise Missing('Order not found.')
    payload = json.loads(row['payload'])
    assert_non_sensitive_order(payload, key)
    return {'id': row['id'], 'data': payload, 'updated_at': row['updated_at']}

def list_orders(limit=100, offset=0):
    with connection() as con:
        rows = con.execute('SELECT id,updated_at FROM orders ORDER BY id LIMIT ? OFFSET ?', (limit,offset)).fetchall()
    return [dict(row) for row in rows]

def public_run(row, snapshot=False):
    item = dict(row)
    payload = item.pop('order_snapshot')
    if snapshot:
        protected = json.loads(payload)
        assert_non_sensitive_order(protected, row['order_id'])
        item['order'] = protected
    item['final_order_submitted'] = bool(item.get('final_order_submitted', 0))
    return item

def start_run(key, run_id):
    with connection() as con:
        con.execute('BEGIN IMMEDIATE')
        previous = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        if previous:
            if previous['order_id'] != key:
                raise Conflict('Run ID already belongs to another order.')
            return public_run(previous, snapshot=True)
        order = con.execute('SELECT payload FROM orders WHERE id=?', (key,)).fetchone()
        if order is None:
            raise Missing('Order not found.')
        assert_non_sensitive_order(json.loads(order['payload']), key)
        demo = con.execute('SELECT * FROM demo_order_sources WHERE order_id=?', (key,)).fetchone()
        if demo:
            if os.environ.get('ALLCONNECT_AUTHORIZED_DEMO') != '1':
                raise Conflict('Fresh orders require explicitly authorized demo mode in the API process.')
            _check_demo_history(con, demo['source_id'], json.loads(demo['verified_runs']))
        elif con.execute('SELECT 1 FROM demo_order_sources WHERE source_id=? LIMIT 1', (key,)).fetchone():
            _check_demo_history(con, key, {})
        if con.execute("SELECT id FROM runs WHERE order_id=? AND status='running'", (key,)).fetchone():
            raise Conflict('An active run already exists. Check GET /runs before retrying.')
        if con.execute(
            '''SELECT 1 FROM runs WHERE order_id=?
               AND (final_order_submitted=1 OR submission_state='confirmed') LIMIT 1''',
            (key,),
        ).fetchone():
            raise Conflict('This order has a confirmed submission and cannot be run again.')
        if con.execute(
            '''SELECT 1 FROM runs WHERE order_id=?
               AND (submission_state IN ('attempting','ambiguous','unknown')
                    OR submission_state IS NULL
                    OR submission_state NOT IN ('not_attempted','not_submitted','confirmed')
                    OR (status='installation_completed' AND submission_state='not_attempted'))
               LIMIT 1''',
            (key,),
        ).fetchone():
            raise Conflict('A previous submission outcome is unresolved. Verify the simulator outcome before retesting; do not automatically retry.')
        if con.execute("SELECT 1 FROM runs WHERE order_id=? AND status='CANCELLED_BY_USER' AND cancel_verified=0",
                       (key,)).fetchone():
            raise Conflict('Verify the stopped run and simulator outcome through recovery before restarting.')
        stamp = now()
        con.execute('''INSERT INTO runs (
            id,order_id,status,stage,error_code,started_at,updated_at,finished_at,
            order_snapshot,final_order_submitted,submission_state
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                    (run_id,key,'running','opening simulator',None,stamp,stamp,None,
                     order['payload'],0,'not_attempted'))
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        journal.append(con, run_id, 'started')
    return public_run(row)


def request_cancel(run_id, reason='operator', *, worker_stopped=False):
    if reason not in {'operator', 'stop', 'cancel', 'interrupt', 'input_closed'}:
        raise ValueError('Unknown cancellation reason.')
    with connection() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise Missing('Run not found.')
        if row['status'] != 'running' or row['stopped_at']:
            return public_run(row)
        if not row['cancel_reason']:
            con.execute('UPDATE runs SET cancel_reason=?, updated_at=? WHERE id=?', (reason, now(), run_id))
            journal.append(con, run_id, 'cancellation_requested')
        active = con.execute('SELECT 1 FROM run_workers WHERE run_id=? AND active=1', (run_id,)).fetchone()
        if worker_stopped or not active:
            state = row['submission_state']
            status = 'CANCELLED_BY_USER'
            code = 'interrupted'
            if state == 'confirmed':
                status, code = 'installation_completed', None
            elif state not in {'not_attempted', 'not_submitted'}:
                state, status, code = 'ambiguous', 'running', 'AMBIGUOUS_SUBMISSION'
            stamp = now()
            con.execute('''UPDATE runs SET status=?,submission_state=?,error_code=?,updated_at=?,
                stopped_at=?,finished_at=? WHERE id=?''',
                        (status, state, code, stamp, stamp, stamp if status in TERMINAL else None, run_id))
            journal.append(con, run_id, 'stopped')
            journal.append(con, run_id, 'result')
        return public_run(con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone())


def claim_submission_action(run_id, expected, state):
    """Atomically claim a non-repeatable browser action before clicking."""
    if (expected, state) not in {('not_attempted', 'attempting'), ('attempting', 'placing')}:
        raise ValueError('Invalid submission action.')
    with connection() as con:
        changed = con.execute("UPDATE runs SET submission_state=? WHERE id=? AND status='running' AND cancel_reason IS NULL AND submission_state=?",
                              (state, run_id, expected))
        if changed.rowcount == 1 and state == 'attempting':
            con.execute("UPDATE runs SET authorization='approved' WHERE id=?", (run_id,))
            journal.append(con, run_id, 'authorization_approved')
        if changed.rowcount != 1:
            raise Conflict('Submission action already attempted or unresolved; verify simulator status before retrying.')

def set_submission_state(run_id, state):
    allowed = {'not_attempted', 'attempting', 'placing', 'ambiguous', 'confirmed', 'not_submitted', 'unknown'}
    if state not in allowed:
        raise ValueError('Invalid submission state.')
    with connection() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise Missing('Run not found.')
        old = row['submission_state'] if 'submission_state' in row.keys() else 'not_attempted'
        if old == state:
            return public_run(row)
        transitions = {
            'not_attempted': {'attempting'},
            'attempting': {'placing', 'confirmed', 'ambiguous', 'unknown'},
            'placing': {'confirmed', 'ambiguous', 'unknown'},
            'ambiguous': {'confirmed', 'not_submitted', 'unknown'},
            'confirmed': set(),
            'not_submitted': set(),
        }
        if row['status'] != 'running' or state not in transitions.get(old, set()):
            raise Conflict('Submission state cannot be changed from its current state.')
        submitted = int(state == 'confirmed')
        con.execute(
            'UPDATE runs SET submission_state=?, final_order_submitted=? WHERE id=?',
            (state, submitted, run_id),
        )
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
    return public_run(row)

def save_order_confirmation(run_id, provider_order_id, plan, screenshot_path):
    if not all(isinstance(value, str) and value.strip() for value in (provider_order_id, plan, screenshot_path)):
        raise ValueError('Confirmation fields must be nonempty strings.')
    with connection() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise Missing('Run not found.')
        snapshot = json.loads(row['order_snapshot'])
        if row['status'] != 'running' or row['submission_state'] not in ('attempting', 'placing'):
            raise Conflict('Confirmation requires an active submission attempt.')
        replacement = con.execute(
            'SELECT selected_plan FROM plan_replacements WHERE run_id=?', (run_id,)
        ).fetchone()
        expected_plan = replacement['selected_plan'] if replacement else snapshot.get('Plan', '')
        if expected_plan.strip().casefold() != plan.strip().casefold():
            raise Conflict('Confirmed plan does not match the order.')
        con.execute('INSERT INTO order_confirmations VALUES (?,?,?,?)',
                    (run_id, provider_order_id, plan, screenshot_path))
        con.execute("UPDATE runs SET submission_state='confirmed', final_order_submitted=1 WHERE id=?", (run_id,))

def get_order_confirmation(run_id):
    with connection() as con:
        row = con.execute('SELECT provider_order_id, plan FROM order_confirmations WHERE run_id=?', (run_id,)).fetchone()
    return dict(row) if row else None

def save_plan_replacement(run_id, selection):
    """Persist an explicitly confirmed replacement without changing the order snapshot."""
    required = ('provider', 'provider_id', 'plan', 'price')
    if not isinstance(selection, dict) or any(
        not isinstance(selection.get(key), str) or not selection[key].strip()
        or len(selection[key]) > 160 for key in required
    ):
        raise ValueError('Provider and plan selection fields are invalid.')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', selection['provider_id']):
        raise ValueError('Provider identifier is invalid.')
    try:
        selected_price = Decimal(selection['price'].replace('$', '').strip())
        if not selected_price.is_finite() or selected_price < 0:
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError('Selected plan price is invalid.') from None
    with connection() as con:
        con.execute('BEGIN IMMEDIATE')
        run = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        if run is None:
            raise Missing('Run not found.')
        if run['status'] != 'running' or run['submission_state'] != 'not_attempted':
            raise Conflict('A plan replacement can only be recorded before submission begins.')
        if con.execute('SELECT 1 FROM plan_replacements WHERE run_id=?', (run_id,)).fetchone():
            raise Conflict('A confirmed plan replacement is already recorded for this run.')
        original = json.loads(run['order_snapshot'])
        try:
            original_price = Decimal(str(original['Base Price']))
        except (KeyError, InvalidOperation, TypeError):
            raise ValueError('Original plan price is invalid.') from None
        original_fields = {
            'provider': str(original.get('Provider', '')),
            'provider_id': str(original.get('Provider ID', '')),
            'plan': str(original.get('Plan', '')),
        }
        differences = []
        for key, label in (('provider', 'Provider'), ('plan', 'Plan')):
            if original_fields[key].casefold() != selection[key].casefold():
                differences.append(f"{label}: {original_fields[key]} -> {selection[key]}")
        if original_price != selected_price:
            differences.append(f"Price: ${original_price:.2f} -> ${selected_price:.2f}")
        original_speed = re.search(r'\d+(?:\.\d+)?\s*(?:Mbps|Gbps|Gigabit)', original_fields['plan'], re.I)
        selected_speed = re.search(r'\d+(?:\.\d+)?\s*(?:Mbps|Gbps|Gigabit)', selection['plan'], re.I)
        old_speed = original_speed[0] if original_speed else 'unspecified'
        new_speed = selected_speed[0] if selected_speed else 'unspecified'
        if old_speed.casefold() != new_speed.casefold():
            differences.append(f'Speed: {old_speed} -> {new_speed}')
        con.execute('''INSERT INTO plan_replacements VALUES (?,?,?,?,?,?,?,?,?,?,?)''', (
            run_id, original_fields['provider'], original_fields['provider_id'],
            original_fields['plan'], f'{original_price:.2f}', selection['provider'],
            selection['provider_id'], selection['plan'], f'{selected_price:.2f}',
            json.dumps(differences), now(),
        ))
        return {'run_id': run_id,
                'original': {**original_fields, 'price': f'{original_price:.2f}'},
                'selected': {'provider': selection['provider'],
                             'provider_id': selection['provider_id'],
                             'plan': selection['plan'], 'price': f'{selected_price:.2f}'},
                'differences': differences, 'confirmed': True}

def get_plan_replacement(run_id):
    with connection() as con:
        row = con.execute('SELECT * FROM plan_replacements WHERE run_id=?', (run_id,)).fetchone()
    if row is None:
        raise Missing('Plan replacement not found.')
    item = dict(row)
    item['differences'] = json.loads(item['differences'])
    return item

def save_provider_observation(run_id, case_id, expected_status):
    if case_id != 'A3' or expected_status not in {'PASS', 'FAIL'}:
        raise ValueError('Provider observation fields are invalid.')
    with connection() as con:
        con.execute('BEGIN IMMEDIATE')
        run = con.execute('SELECT status,submission_state FROM runs WHERE id=?', (run_id,)).fetchone()
        if run is None:
            raise Missing('Run not found.')
        if run['status'] != 'running' or run['submission_state'] != 'not_attempted':
            raise Conflict('Provider availability can only be recorded before submission begins.')
        con.execute('''INSERT OR IGNORE INTO provider_observations
            (run_id,case_id,expected_status,observed_at) VALUES(?,?,?,?)''',
            (run_id, case_id, expected_status, now()))
        recorded = con.execute('SELECT case_id,expected_status FROM provider_observations WHERE run_id=?',
                               (run_id,)).fetchone()
        return {'run_id': run_id, 'case_id': recorded['case_id'],
                'expected_status': recorded['expected_status']}

def get_provider_observation(run_id):
    with connection() as con:
        row = con.execute('SELECT * FROM provider_observations WHERE run_id=?', (run_id,)).fetchone()
    if row is None:
        raise Missing('Provider observation not found.')
    return dict(row)

def resolve_ambiguous_submission(run_id, *, submitted):
    """Resolve only after manual simulator verification; never retries submission."""
    if not isinstance(submitted, bool):
        raise ValueError('Provide a verified boolean submission outcome.')
    state = 'confirmed' if submitted else 'not_submitted'
    with connection() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise Missing('Run not found.')
        if row['status'] != 'running' or row['submission_state'] not in (
            'attempting', 'ambiguous'
        ):
            raise Conflict('Run is not awaiting submission recovery.')
        stamp = now()
        if submitted:
            con.execute('''UPDATE runs SET submission_state='confirmed', final_order_submitted=1,
                status='installation_completed', stage='order submitted', error_code=NULL,
                updated_at=?, finished_at=? WHERE id=?''', (stamp, stamp, run_id))
        else:
            con.execute('''UPDATE runs SET submission_state='not_submitted', final_order_submitted=0,
                status='failed', stage='manual recovery', error_code='manual_recovery',
                updated_at=?, finished_at=? WHERE id=?''', (stamp, stamp, run_id))
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
    return public_run(row)

def update_run(run_id, status, stage, error_code=None):
    if stage not in SAFE_STAGES:
        raise ValueError('Use a predefined workflow stage without customer values.')
    if status not in TERMINAL | {'running'}:
        raise ValueError('Invalid run status.')
    if error_code is not None and error_code not in ERROR_CODES:
        raise ValueError('Invalid error code.')
    with connection() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise Missing('Run not found.')
        if status == 'installation_completed' and (
            row['submission_state'] != 'confirmed'
            or not bool(row['final_order_submitted'])
        ):
            raise Conflict('Completion requires persisted simulator submission confirmation.')
        if (row['cancel_reason'] or row['stopped_at']) and row['status'] == 'running':
            raise Conflict('Cancellation requested.')
        if row['status'] != 'running':
            if row['status'] == status and row['stage'] == stage and row['error_code'] == error_code:
                return public_run(row)
            raise Conflict('A finished run cannot be changed or restarted.')
        stamp = now()
        con.execute('UPDATE runs SET status=?,stage=?,error_code=?,updated_at=?,finished_at=? WHERE id=?',
                    (status,stage,error_code,stamp,stamp if status in TERMINAL else None,run_id))
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        if status in TERMINAL or error_code == 'AMBIGUOUS_SUBMISSION':
            con.execute('UPDATE runs SET stopped_at=? WHERE id=?', (stamp, run_id))
            if error_code in {'NETWORK_ERROR','SERVER_ERROR'}:
                journal.append(con, run_id, error_code.lower())
            journal.append(con, run_id, 'stopped')
            journal.append(con, run_id, 'result')
        else:
            journal.append(con, run_id, 'stage_started' if stage in journal.STAGES else 'progress')
    return get_run(run_id)


def register_run_worker(run_id, worker_id, worker_pid=None):
    """Persist a non-sensitive worker lease before simulator automation starts."""
    worker_pid = os.getpid() if worker_pid is None else int(worker_pid)
    stamp = now()
    with connection() as con:
        con.execute('BEGIN IMMEDIATE')
        run = con.execute('SELECT status,cancel_reason,stopped_at FROM runs WHERE id=?', (run_id,)).fetchone()
        if run is None:
            raise Missing('Run not found.')
        if run['status'] != 'running' or run['cancel_reason'] or run['stopped_at']:
            raise Conflict('A worker can only attach to an active run.')
        current = con.execute('SELECT * FROM run_workers WHERE run_id=?', (run_id,)).fetchone()
        if current and current['active'] and current['worker_id'] != worker_id:
            raise Conflict('A worker is already registered for this run.')
        con.execute(
            '''INSERT INTO run_workers(run_id,worker_id,worker_pid,heartbeat_at,active)
               VALUES (?,?,?,?,1)
               ON CONFLICT(run_id) DO UPDATE SET worker_id=excluded.worker_id,
                 worker_pid=excluded.worker_pid,heartbeat_at=excluded.heartbeat_at,active=1''',
            (run_id, worker_id, worker_pid, stamp),
        )
    return get_run_worker(run_id)


def heartbeat_run_worker(run_id, worker_id):
    with connection() as con:
        cursor = con.execute(
            'UPDATE run_workers SET heartbeat_at=? WHERE run_id=? AND worker_id=? AND active=1',
            (now(), run_id, worker_id),
        )
        if cursor.rowcount != 1:
            raise Conflict('Worker lease is no longer active.')


def unregister_run_worker(run_id, worker_id):
    with connection() as con:
        con.execute(
            'UPDATE run_workers SET active=0,heartbeat_at=? WHERE run_id=? AND worker_id=?',
            (now(), run_id, worker_id),
        )
    return get_run_worker(run_id)


def get_run_worker(run_id):
    with connection() as con:
        row = con.execute('SELECT * FROM run_workers WHERE run_id=?', (run_id,)).fetchone()
    return dict(row) if row else None


def _pid_is_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False


def _recovery_state_matches(row, outcome):
    return (
        outcome == 'submitted'
        and row['status'] == 'installation_completed'
        and row['submission_state'] == 'confirmed'
        and bool(row['final_order_submitted'])
        and row['stage'] == 'order submitted'
        and row['error_code'] == 'manual_recovery'
    ) or (
        outcome == 'not_submitted'
        and row['status'] == 'failed'
        and row['submission_state'] == 'not_submitted'
        and not bool(row['final_order_submitted'])
        and row['stage'] == 'manual recovery'
        and row['error_code'] == 'manual_recovery'
    ) or (
        outcome == 'unknown'
        and row['status'] == 'running'
        and row['submission_state'] == 'ambiguous'
        and not bool(row['final_order_submitted'])
        and row['stage'] == 'submission outcome ambiguous'
        and row['error_code'] == 'manual_recovery'
    )


def recover_stale_run(
    run_id, *, outcome, worker_stopped, local_worker_active=False,
    stale_after_seconds=STALE_RUN_AFTER_SECONDS,
):
    """Idempotently recover only a stale run after explicit operator verification."""
    if outcome not in {'submitted', 'not_submitted', 'unknown'}:
        raise ValueError('Choose submitted, not_submitted, or unknown.')
    if type(worker_stopped) is not bool or type(local_worker_active) is not bool:
        raise ValueError('Worker confirmation values must be boolean.')
    if stale_after_seconds < 0:
        raise ValueError('Stale interval must be nonnegative.')

    with connection() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise Missing('Run not found.')
        if row['status'] == 'CANCELLED_BY_USER':
            active = con.execute('SELECT 1 FROM run_workers WHERE run_id=? AND active=1', (run_id,)).fetchone()
            if (not worker_stopped or local_worker_active or active or outcome != 'not_submitted'
                    or row['submission_state'] not in {'not_attempted', 'not_submitted'}):
                raise Conflict('Confirm that the worker stopped and the simulator shows no submission.')
            if not row['cancel_verified']:
                con.execute("UPDATE runs SET cancel_verified=1, submission_state='not_submitted', updated_at=? WHERE id=?",
                            (now(), run_id))
                journal.append(con, run_id, 'recovery_verified')
            return public_run(con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone())
        if _recovery_state_matches(row, outcome):
            return public_run(row)
        if row['status'] != 'running':
            raise Conflict('Run was already resolved with a different outcome.')
        try:
            updated_at = datetime.fromisoformat(row['updated_at'])
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            raise Conflict('Run timestamp is invalid; manual database review is required.') from None
        if datetime.now(timezone.utc) - updated_at < timedelta(seconds=stale_after_seconds):
            raise Conflict('Run has not exceeded the stale interval.')
        if not worker_stopped:
            raise Conflict('Confirm the API worker and simulator browser are stopped first.')
        if local_worker_active:
            raise Conflict('The run still has an active worker in this API process.')

        worker = con.execute('SELECT * FROM run_workers WHERE run_id=?', (run_id,)).fetchone()
        if worker and worker['active']:
            try:
                heartbeat = datetime.fromisoformat(worker['heartbeat_at'])
                if heartbeat.tzinfo is None:
                    heartbeat = heartbeat.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                raise Conflict('Worker lease timestamp is invalid; manual review is required.') from None
            fresh_heartbeat = (
                datetime.now(timezone.utc) - heartbeat
                < timedelta(seconds=WORKER_HEARTBEAT_TIMEOUT_SECONDS)
            )
            same_process = int(worker['worker_pid']) == os.getpid()
            if fresh_heartbeat or (not same_process and _pid_is_alive(worker['worker_pid'])):
                raise Conflict('A registered automation worker is still active.')

        state_by_outcome = {
            'submitted': ('confirmed', 'installation_completed', 'order submitted', 1),
            'not_submitted': ('not_submitted', 'failed', 'manual recovery', 0),
            'unknown': ('ambiguous', 'running', 'submission outcome ambiguous', 0),
        }
        submission_state, status, stage, submitted_flag = state_by_outcome[outcome]
        if row['submission_state'] == 'confirmed' and outcome != 'submitted':
            raise Conflict('Persisted simulator confirmation cannot be reversed.')
        if row['submission_state'] == 'not_submitted' and outcome != 'not_submitted':
            raise Conflict('Persisted non-submission confirmation cannot be reversed.')
        stamp = now()
        con.execute(
            '''UPDATE runs SET status=?,stage=?,error_code='manual_recovery',
               submission_state=?,final_order_submitted=?,updated_at=?,finished_at=?
               WHERE id=?''',
            (status, stage, submission_state, submitted_flag, stamp,
             stamp if status in TERMINAL else None, run_id),
        )
        con.execute(
            'UPDATE run_workers SET active=0,heartbeat_at=? WHERE run_id=?',
            (stamp, run_id),
        )
        journal.append(con, run_id, 'result')
        updated = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
    return public_run(updated)

def list_runs(limit=100, offset=0):
    with connection() as con:
        rows = con.execute('SELECT * FROM runs ORDER BY started_at DESC LIMIT ? OFFSET ?', (limit,offset)).fetchall()
    return [public_run(row) for row in rows]

def get_run_order(run_id):
    with connection() as con:
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise Missing('Run not found.')
        return public_run(row, snapshot=True)['order']


def get_run(run_id):
    with connection() as con:
        row = con.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
    if row is None:
        raise Missing('Run not found.')
    return public_run(row)


def check_stored_protection():
    """Refuse to serve a database containing sensitive fields or ciphertext."""
    with connection() as con:
        for row in con.execute('SELECT id,payload FROM orders'):
            assert_non_sensitive_order(json.loads(row['payload']), row['id'])
        for row in con.execute('SELECT order_id,order_snapshot,stage FROM runs'):
            assert_non_sensitive_order(json.loads(row['order_snapshot']), row['order_id'])
            if row['stage'] not in SAFE_STAGES:
                raise ValueError('A legacy run needs migration to safe stage metadata.')
