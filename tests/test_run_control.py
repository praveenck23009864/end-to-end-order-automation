"""Offline simulator fixtures for the worker stop boundary and recovery protocol."""
import json
import threading
import time
from pathlib import Path

from cryptography.fernet import Fernet
from playwright.sync_api import sync_playwright
import pytest

import api_client
import database as db
import error_recovery as recovery
import new
import recovery_cli
import recovery_store as store
import run_from_api as workflow
import run_journal as journal


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'control.db')
    monkeypatch.setenv('ALLCONNECT_AUTHORIZED_DEMO', '1')
    monkeypatch.setattr(store, '_cipher', lambda: cipher)
    cipher = Fernet(Fernet.generate_key())
    db.init_db()
    order = {'Customer ID': '1', 'Test Case ID': 'A2', 'Zip': '00000'}
    db.import_orders({'1': order})
    db.start_run('1', 'fixture')
    return order


@pytest.fixture
def controller(run, monkeypatch):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.route('**/*', lambda route: route.fulfill(body='<html></html>', content_type='text/html'))
        page.goto(new.URL)
        ctl = recovery.Controller(page, dict(run), 'fixture', timeout=5)
        monkeypatch.setattr(ctl, 'screenshot', lambda: None)
        ctl.attach()
        try:
            yield ctl
        finally:
            ctl.close()
            browser.close()


def test_all_synthetic_scenarios_share_the_thirteen_stages(run):
    records = json.loads(Path('provider_xx_61_test_scenarios_filled.json').read_text(encoding='utf-8-sig'))['scenarios']
    assert len(records) == 61
    for scenario in records:
        order = scenario['order_payload']
        workflow.require_synthetic_order(order)
        new.validate_order(order)
        assert tuple(name for name, _ in workflow.build_steps(None, order)) == journal.STAGES


@pytest.mark.parametrize('state', ['not_attempted', 'attempting', 'placing'])
def test_cancellation_serializes_with_submission_and_keeps_progress(run, state):
    db.register_run_worker('fixture', 'worker')
    stage = journal.STAGES[0]
    db.update_run('fixture', 'running', stage)
    journal.emit('fixture', 'step_verified')
    if state != 'not_attempted':
        db.claim_submission_action('fixture', 'not_attempted', 'attempting')
    if state == 'placing':
        db.claim_submission_action('fixture', 'attempting', 'placing')
    assert db.request_cancel('fixture', 'stop')['status'] == 'running'
    with pytest.raises(db.Conflict):
        db.claim_submission_action('fixture', 'attempting' if state != 'not_attempted' else state,
                                   'placing' if state != 'not_attempted' else 'attempting')
    result = db.request_cancel('fixture', worker_stopped=True)
    assert db.request_cancel('fixture') == result
    snap = journal.current('fixture')
    assert snap['completed'] == [stage] and snap['percent'] == 7 and snap['cancellation_reason'] == 'stop'
    if state != 'not_attempted':
        assert result['submission_state'] == 'ambiguous' and snap['stopped']
        with pytest.raises(db.Conflict):
            db.start_run('1', 'duplicate')
    else:
        assert result['status'] == 'CANCELLED_BY_USER'
        with pytest.raises(db.Conflict):
            db.start_run('1', 'unverified')
        with pytest.raises(db.Conflict):
            db.recover_stale_run('fixture', outcome='not_submitted', worker_stopped=True)
        db.unregister_run_worker('fixture', 'worker')
        db.recover_stale_run('fixture', outcome='not_submitted', worker_stopped=True)
        assert db.start_run('1', 'verified')['status'] == 'running'


def test_percentage_requires_all_verified_stages_and_confirmation(run):
    for n, stage in enumerate(journal.STAGES):
        db.update_run('fixture', 'running', stage)
        assert journal.current('fixture')['percent'] == 100 * n // 13
        if stage == 'Submit Order':
            db.claim_submission_action('fixture', 'not_attempted', 'attempting')
        if stage == 'Place Order':
            db.claim_submission_action('fixture', 'attempting', 'placing')
            db.set_submission_state('fixture', 'confirmed')
        journal.emit('fixture', 'step_verified')
    assert journal.current('fixture')['percent'] == 99
    db.update_run('fixture', 'installation_completed', 'order submitted')
    snap = journal.current('fixture')
    assert snap['percent'] == 100 and snap['authorization'] == 'approved' and snap['pending'] == []


@pytest.mark.parametrize('answer', ['STOP', 'CANCEL', KeyboardInterrupt()])
def test_foreground_cancellation(run, monkeypatch, answer):
    def read(_):
        if isinstance(answer, BaseException):
            raise answer
        return answer
    monkeypatch.setattr(api_client, 'get_intervention', lambda _: None if db.get_run('fixture')['cancel_reason']
                        else {'stage': journal.STAGES[0], 'classification':'validation', 'message':'Review input'})
    monkeypatch.setattr(api_client, 'get_run', db.get_run)
    monkeypatch.setattr(api_client, 'cancel_run', db.request_cancel)
    recovery_cli.attend('fixture', reader=read, output=lambda _: None, sleep=lambda _: None)
    assert db.get_run('fixture')['status'] == 'CANCELLED_BY_USER'


def test_stop_interrupts_an_inflight_browser_wait(controller):
    db.register_run_worker('fixture', 'worker')
    stop = threading.Timer(.2, db.request_cancel, args=('fixture',))
    stop.start()
    try:
        with pytest.raises(Exception):
            controller.page.get_by_role('button', name='absent').click(timeout=12000)
        with pytest.raises(recovery.RecoveryStopped):
            controller.check_stop()
        assert controller.cancelled
    finally:
        stop.join()


@pytest.mark.parametrize('failure', ['NETWORK_ERROR','SERVER_ERROR'])
def test_network_failure_disables_actions_without_retry(controller, failure):
    attempts = []
    def intercept(route):
        attempts.append(1)
        if failure == 'NETWORK_ERROR':
            route.abort('failed')
        else:
            route.fulfill(status=503, body='private response')
    controller.page.route('**/fixture', intercept)
    with pytest.raises(Exception):
        controller.run_stage(journal.STAGES[0], lambda: controller.page.goto(new.URL+'fixture'), journal.STAGES[1])
    with pytest.raises(recovery.RecoveryStopped) as caught:
        controller.check_stop()
    assert caught.value.classification == failure
    assert attempts == [1] and not store.get('fixture')


@pytest.mark.parametrize('manual', [False,True])
def test_correction_and_manual_recovery_require_verified_destination(controller, manual, monkeypatch):
    ctl, page = controller, controller.page
    stage, destination = journal.STAGES[:2]
    db.update_run('fixture', 'running', stage)
    page.set_content("""<label>Zip<input required pattern="[0-9]{5}"></label>
        <button onclick="document.body.innerHTML='<p>Address Matched Proceed to the next screen</p>'">Continue</button>
        <button onclick="document.body.innerHTML='<p>Address Matched Proceed to the next screen</p>'">Forward</button>""")
    if manual:
        page.set_content('<div>Unexpected page layout</div>')
    response = store.response
    def answer(run_id, key):
        request = store.get(run_id, key)
        if request['status'] == 'pending':
            if manual:
                page.set_content('<p>Address Matched Proceed to the next screen</p>')
            if manual:
                value = 'DONE'
            elif request['field']:
                value = '12345'
            elif 'Correction applied' in request['message']:
                value = '2'
            else:
                value = '1'
            store.respond(run_id, key, value, confirmed=True)
        return response(run_id, key)
    monkeypatch.setattr(store, 'response', answer)
    monkeypatch.setattr(recovery, 'expected_message', lambda *_: True)
    ctl.stage = stage
    ctl.recover(stage, destination, RuntimeError(), ['Unexpected layout' if manual else 'Invalid Zip'])
    assert recovery.observed_stage(page, destination)
    assert db.get_run_order('fixture')['Zip'] == '00000'
    events = journal.history('fixture', 0)
    assert '12345' not in json.dumps(events)
    assert 'expected_scenario_error' in {e['type'] for e in events}
    assert events[-1]['type'] == 'resumed'
    assert store.history('fixture')[-1]['outcome'] == 'verified'
    assert (ctl.order['Zip'] == '12345') != manual


def test_modal_overlay_excludes_blocked_background_and_lists_suggestions(controller):
    page = controller.page
    page.set_content('''<button id="background">Forward</button>
      <div class="ui-widget-overlay ui-front"></div>
      <div class="ui-dialog ui-front"><p>Address Not Matched — Did you mean:</p>
        <button id="suggestion" onclick="this.dataset.clicks='1'">99901 Example Street</button>
        <label><input type="radio" aria-label="Choose 99901">Suggested address</label>
      </div>''')
    controls = recovery.discover_actions(page, controller.order)
    labels = [item['label'] for item in controls]
    assert 'Forward' not in labels
    assert any('99901 Example Street' in label for label in labels)
    assert any(item.get('type') == 'radio' for item in controls)
    messages = recovery.collect_messages(page)
    assert any('Address Not Matched' in message for message in messages)


def test_a1_address_suggestion_checkpoint_requires_the_configured_zip(controller):
    controller.order.update({'Test Case ID': 'A1', 'Zip': '99901'})
    controller.page._order_zip = '99901'
    controller.page.set_content('''<div role="dialog" aria-modal="true">
      <p>Address Not Matched. We couldn't match this address. Did you mean:</p>
      <button>99901 suggested address</button></div>''')
    assert new.detect_a1_address_not_found(controller.page)
    assert controller.page._a1_suggestions_verified is True


def test_modal_option_requires_confirmed_fresh_click_and_rejects_stale_choice(controller):
    page = controller.page
    page.set_content('''<button id="background">Forward</button>
      <div class="ui-widget-overlay"></div>
      <div role="dialog" aria-modal="true"><button id="choice" onclick="this.dataset.clicks='1'">99901 suggested address</button></div>''')
    options = recovery.discover_actions(page, controller.order)
    assert len(options) == 1
    assert recovery.select_action(page, options, '1', controller.order)
    assert page.locator('#choice').evaluate('(e) => e.dataset.clicks || "0"') == '1'
    fresh = recovery.discover_actions(page, controller.order)
    page.locator('#choice').evaluate('(e) => e.textContent = "Changed address"')
    assert not recovery.select_action(page, fresh, '1', controller.order)
    assert page.locator('#background').evaluate('(e) => e.dataset.clicks || "0"') == '0'


def test_modal_navigation_without_controller_never_clicks_background(controller, monkeypatch):
    page = controller.page
    page.set_content('''<button id="background" onclick="this.dataset.clicked='1'">Forward</button>
      <div class="ui-widget-overlay"></div><div role="dialog">Address validation failed</div>''')
    token = recovery.ACTIVE.set(None)
    try:
        with pytest.raises(new.BrowserWorkflowError):
            new.navigate_safely(page, page, lambda: False, 'test')
    finally:
        recovery.ACTIVE.reset(token)
    assert page.locator('#background').evaluate('(e) => e.dataset.clicked || "0"') == '0'
