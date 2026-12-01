# ProviderXX Order Automation

## Runtime security flow

The runner collects SSN, DOB, and payment card fields at runtime using masked
input. It obtains the authenticated API's RSA public key, encrypts exactly these
eight values as compact JWE (`RSA-OAEP-256` + `A256GCM`), and submits the JWE
once. The API validates the protected header, schema, order/run binding, expiry,
and single-use request ID, then decrypts in memory. SQLite may retain only the
SHA-256 digest and expiry of a consumed random request ID for replay prevention;
it never retains the JWE or decrypted values. The API process launches and
owns Playwright, fills the relevant simulator fields, and clears references in
`finally`. Decrypted values and JWE tokens are not put in API responses,
ordinary order dictionaries, SQLite, or application logs. Python and Chromium
cannot guarantee zeroization of every memory copy.

Billing selection and billing address fields remain ordinary customer/order
data. They are excluded from the JWE schema, input collector, encryption, and
decryption. When billing is different, Playwright chooses No, waits for the
conditional fields, reads the address, city, state, and ZIP from the existing
order, and stops with a validation error if any are missing. It never substitutes
the service address. When it is the same, Playwright chooses Yes and does not
fill separate address fields.

The payment workflow verifies the mandatory disclosure, enters the runtime card
values, verifies the billing choice, and stops for manual review. It does not
click Forward or submit an order. EZ Enroll Yes uses the payment review; EZ
Enroll No retains its existing installation navigation. No real card data
should be used in simulator testing.

## RSA keys

The RSA-3072 key ring is stored outside the repository at
`%LOCALAPPDATA%\AllconnectAutomation\cse-rsa-3072.dpapi`. DPAPI protects the
key ring for the current Windows account. The existing
`%LOCALAPPDATA%\AllconnectAutomation\secrets.dpapi` API credential store is
separate and is not overwritten by CSE setup. The RSA private key is never
served; the authenticated public-key endpoint returns only the public JWK and
`kid`.

Run the API and runner as the same Windows account that created the DPAPI
protected key ring. Preserve that protected file and its account/computer
context for recovery; losing access to it makes existing ciphertext
undecryptable. Key rotation uses a new `kid` and retains old decryption keys in
the protected ring. Do not delete the ring or regenerate keys as a recovery
shortcut. CSE key setup is lazy: the first key access creates a key only if no
usable ring exists.

## Local setup

Install the maintained JOSE dependency in the project's Python 3.11 environment:

```powershell
cd D:\end-to-end-order-automation-run
.\.venv\Scripts\python.exe -m pip install -r .\requirements-sensitive.txt
```

The API uses `allconnect_demo.db` in the project directory. Inherited
`ALLCONNECT_DB` environment values are ignored so the API cannot silently load
a different stale database.

Start the authenticated local API:

```powershell
.\.venv\Scripts\python.exe -m uvicorn api:app --host 127.0.0.1 --port 8000 --no-access-log
```

In another terminal under the same account, run the masked-input client:

```powershell
cd D:\end-to-end-order-automation-run
.\.venv\Scripts\python.exe .\run_from_api.py
```

Non-local API communication must use HTTPS. The client rejects non-HTTPS
non-loopback URLs. Keep debug logging, screenshots, traces, video, and HAR
recording disabled during sensitive entry. Do not add request-body logging.

## Live run events and optional webhooks

Authenticated clients can follow a run over `ws://127.0.0.1:8000/ws/runs/{run_id}`
using the API bearer token as the `token` query parameter (or an Authorization
header from clients that support it). Events include stage progress, sanitized
simulator errors, execution status and confirmed provider order IDs. Reconnect
with the same run ID to receive a current status snapshot followed by live events.
Screenshot references are filenames only; retrieve a reference through the
authenticated `/runs/{run_id}/screenshots/{filename}` route. Screenshots remain
local and are not included in WebSocket messages.

Webhooks are disabled unless both `ALLCONNECT_WEBHOOK_URL` and
`ALLCONNECT_WEBHOOK_SECRET` are configured. Use an approved public HTTPS endpoint
and a high-entropy secret. Notifications contain only event ID, event type, run
ID, status and confirmed provider order ID. Requests carry an
`X-Allconnect-Signature: sha256=...` HMAC-SHA256 signature, use a four-second
timeout and at most three delivery attempts. Webhook failures do not affect the
workflow or retry order submission.

## Stale run recovery

Workers register a non-sensitive process ID and heartbeat in `run_workers`.
Recovery requires the run to be at least 15 minutes past its last progress
update, the API's worker check to find no active worker, and an explicit
operator confirmation that its Playwright browser is stopped. Age alone never
resolves a run. Legacy runs without a worker lease require the same manual
process check.

Before recovery, inspect the simulator's persisted order/confirmation status.
Then use the authenticated recovery command:

```powershell
.\.venv\Scripts\python.exe .\recover_stale_runs.py
```

Choose `submitted` only when the simulator confirms the order, `not submitted`
only when the simulator confirms it was not accepted, or `unknown` when the
result cannot be established. Unknown remains active and blocks another run.
Recovery never resubmits an order. `final_order_submitted` becomes true only
after a persisted simulator confirmation.

## Existing data and migration

New imports, run snapshots, and database reads reject sensitive identity/payment
fields and legacy encrypted envelopes. `scrub_sensitive_data.py` can redact
legacy sensitive keys while preserving order/run rows, but review and back up
the database and JSON exports under the organization's data-retention process
before running it. SQLite WAL/VACUUM cannot guarantee forensic erasure from
backups, snapshots, filesystem journals, or storage media. This utility does
not modify or delete the DPAPI key files.

## Validation

Run the tests with the project Python environment:

```powershell
.\.venv\Scripts\python.exe -m py_compile new.py run_from_api.py sensitive_data.py api.py api_client.py database.py jwe_crypto.py sensitive_schemas.py sensitive_input.py
.\.venv\Scripts\python.exe -m pytest -q
```

Tests use synthetic identity and payment values and mocked/local browser pages;
they do not submit a real order.

## Scenario fixture validation and database synchronization

The primary order fixture is `providerxx_61_sample_order_payloads.json`. The
acceptance reference is `provider_xx_61_test_scenarios.json`. Validate and
preview the scenarios without opening a browser:

```powershell
.\.venv\Scripts\python.exe .\run_json_scenarios.py --all --dry-run
.\.venv\Scripts\python.exe .\run_json_scenarios.py --case A1 --dry-run
.\.venv\Scripts\python.exe .\run_json_scenarios.py --category A --dry-run
```

The runner checks the 61 unique IDs, string Call IDs, sensitive-field exclusion,
scenario metadata, ZIP triggers, required sample fields, and A2's intentionally
empty apartment unit. The current interactive API runner has a manual-review
browser pause and does not return machine-readable per-scenario simulator
assertions to an orchestrator. Therefore `--execute` currently records BLOCKED
and does not open a browser or collect secure input. Do not treat a dry run as a
simulator result. Actual execution requires an available operator secure-input
session and an assertion-capable integration with the configured simulator.

Preview database synchronization before applying any change:

```powershell
.\.venv\Scripts\python.exe .\sync_test_scenarios_to_db.py --dry-run
.\.venv\Scripts\python.exe .\fill_scenario_db.py
```

`sync_test_scenarios_to_db.py` synchronizes descriptive metadata while
preserving M1-M5 and skipping orders with active worker leases, active runs or
unresolved/confirmed submission outcomes. `fill_scenario_db.py` previews and
synchronizes the fixture-defined synthetic order fields from the primary JSON,
preserving order IDs and intentional empty values. The current database
has legacy sensitive-key content on K7-K21; those records are skipped. Do not
apply a fill to those records or restore legacy encrypted values. For an
approved eligible update, stop the API/workers, review the dry-run output, then
use `--apply` with `fill_scenario_db.py`; it makes a SQLite backup before the
write. `database.DB_PATH` pins the API to the project's absolute
`allconnect_demo.db` path; inherited `ALLCONNECT_DB` values are ignored.

## JSON scenario selection

`safe_example_config.json` documents local simulator-only defaults without
credentials; the application continues to use its existing constants and DPAPI
credential store.

The implemented selection commands are:

```powershell
.\.venv\Scripts\python.exe .\run_json_scenarios.py --case A1 --dry-run
.\.venv\Scripts\python.exe .\run_json_scenarios.py --category A --dry-run
.\.venv\Scripts\python.exe .\run_json_scenarios.py --all --dry-run
```

To record a requested execution, use `--execute`; until the secure interactive
runner can return observed assertions, this safely records BLOCKED without
opening the browser:

```powershell
.\.venv\Scripts\python.exe .\run_json_scenarios.py --all --execute
```

Reports are written under `reports/`: `baseline_results.json`,
`final_results.json`, `scenario_test_report.csv`, `scenario_test_report.md`,
and `scenario_test_report.html`. They separate actual simulator results from
mock-based results and never include secure runtime input.

## Safe recovery and regression checks

Start the authenticated API with the command in Local setup before using the
existing CLI. In another terminal, use `run_from_api.py`; select a case by its
Test Case ID and enter identity/payment data only through its masked secure
prompts. The ordinary workflow stops at manual review. Do not use a timeout,
browser closure, or expired heartbeat as proof that an order was not submitted.
Before recovery, check persisted simulator confirmation, confirm the worker
and browser are stopped, then run `recover_stale_runs.py`. Choose `unknown` if
the outcome cannot be verified; the run remains blocked. Never retry an
ambiguous submission.
