"""Stage-local recovery with CLI-only decisions and conservative submission guards."""
import asyncio
from contextvars import ContextVar
import run_journal as journal
from datetime import date
from pathlib import Path
import json
import os
import re
import time
from urllib.parse import urlparse

from playwright.sync_api import Error, expect
import recovery_store as store

ACTIVE = ContextVar('automation_recovery', default=None)
FATAL = {'NETWORK_ERROR', 'SERVER_ERROR', 'BROWSER_DISCONNECTED', 'AMBIGUOUS_SUBMISSION'}
FIELDS = {'Address 1', 'Unit Number', 'Zip', 'City', 'State', 'Email Address',
          'Phone Number', 'Install Date', 'Move Date'}
PRIVATE = re.compile(r'ssn|social.security|dob|date.of.birth|card|cvv|cvc|password|credential|token|security.code', re.I)


class RecoveryStopped(RuntimeError):
    def __init__(self, classification, cancelled=False):
        self.classification, self.cancelled = classification, cancelled
        super().__init__(classification + ': automation stopped; inspect the saved stage and simulator status before starting another run.')


def operator_input(prompt):
    controller = ACTIVE.get()
    value = controller.prompt(prompt) if controller else input(prompt)
    if value.strip().upper() in {'STOP','CANCEL'}:
        raise KeyboardInterrupt
    return value


def sanitize(message, order=None, sensitive=None, page=None):
    text = str(message)
    values = []
    for mapping in (order or {}, sensitive or {}):
        values.extend(v for v in mapping.values() if isinstance(v, str) and len(v) >= 2)
    if page is not None:
        for frame in page.frames:
            try:
                values.extend(frame.locator('input,textarea,select').evaluate_all(
                    'els => els.map(e=>e.value).filter(v=>v && v.length>=2)'))
            except Error:
                pass
    for value in sorted(set(values), key=len, reverse=True):
        text = re.sub(re.escape(value), '[private]', text, flags=re.I)
    text = re.sub(r'\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b', '[private email]', text)
    text = re.sub(r'\b(?:\d[ -]?){9,19}\b|\b\d{1,4}[/-]\d{1,2}[/-]\d{1,4}\b', '[private]', text)
    text = re.sub(r'(?i)(password|token|ssn|dob|cvv|cvc|card number)\s*[:=]\s*\S+', r'\1: [private]', text)
    text = re.sub(r'https?://\S+', '[URL omitted]', text)
    return text[:1500]


def validate(field, value):
    if field not in FIELDS or not isinstance(value, str) or not 0 < len(value.strip()) <= 160:
        raise ValueError('Use a supported non-sensitive field and a bounded value.')
    value = value.strip()
    if PRIVATE.search(value) or any(ord(c) < 32 for c in value):
        raise ValueError('Use manual Chromium correction for private input.')
    if field == 'Zip' and not re.fullmatch(r'\d{5}', value):
        raise ValueError('Zip requires five digits.')
    if field == 'Phone Number' and not re.fullmatch(r'\d{10}', value):
        raise ValueError('Phone Number requires ten digits.')
    if field == 'Email Address' and not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value):
        raise ValueError('Email Address format is invalid.')
    if field in {'Install Date', 'Move Date'}:
        try:
            if date.fromisoformat(value).isoformat() != value:
                raise ValueError
        except ValueError:
            raise ValueError('Use a valid YYYY-MM-DD date.') from None
    return value


def classify(error=None, *, network=None, connected=True, submission='not_attempted', message='', field=None, expected=False):
    if submission in {'attempting', 'placing', 'ambiguous', 'unknown'}:
        return 'AMBIGUOUS_SUBMISSION'
    if network:
        return network
    if not connected:
        return 'BROWSER_DISCONNECTED'
    if isinstance(error, RecoveryStopped):
        return error.classification
    if expected:
        return 'EXPECTED_SCENARIO_ERROR'
    if field:
        return 'USER_CORRECTABLE_ERROR'
    if message or isinstance(error, (Error, AssertionError, TimeoutError)):
        # A locator/assertion timeout is not evidence of a failed network request.
        return 'MANUAL_INTERVENTION_REQUIRED'
    return 'UNEXPECTED_ERROR'


def expected_message(order, stage, message):
    """Preserve expected observations independently; never infer a scenario PASS."""
    from run_json_scenarios import REFERENCE_PATH
    refs = json.loads(REFERENCE_PATH.read_text(encoding='utf-8-sig'))['scenarios']
    scenario = next((s for s in refs if s['test_case_id'] == order.get('Test Case ID')), {})
    expected = str(scenario.get('expected_behavior', '')).casefold()
    checkpoint = str(scenario.get('checkpoint', '')).casefold()
    stage_words = set(re.findall(r'[a-z]{4,}', stage.casefold()))
    context = bool(stage_words & set(re.findall(r'[a-z]{4,}', checkpoint)))
    if 'installation' in stage.casefold() and any(w in checkpoint for w in ('credit', 'payment', 'installation')):
        context = True
    words = set(re.findall(r'[a-z]{3,}', expected)) - {'the', 'and', 'with', 'customer', 'should', 'must', 'show', 'display', 'error', 'message', 'test'}
    actual = set(re.findall(r'[a-z]{3,}', message.casefold()))
    return context and len(words & actual) >= 2


def collect_messages(page, *, invalid=True):
    messages = list(getattr(page, '_simulator_dialog_messages', []))
    page._simulator_dialog_messages = []
    # These alert/validation/notice structures already occur in the simulator detector.
    for frame in page.frames:
        for selector in ('[role=alert]', '[role=dialog]', '[role=alertdialog]',
                         '[aria-live=assertive]', '[class*="error" i]', '[class*="validation" i]',
                         '[class*="suggestion" i]', '[class*="autocomplete" i]',
                         '.ui-dialog:visible', '.ui-widget-overlay:visible',
                         '.ui-widget-content.ui-front:visible', '.notice-overlay:visible .notice',
                         '[aria-invalid=true]', 'input:invalid,textarea:invalid,select:invalid'):
            if not invalid and selector.startswith("input:invalid"):
                continue
            for item in frame.locator(selector).all():
                if item.is_visible():
                    message = item.evaluate('e => e.validationMessage || e.innerText || ""')
                    if message and message not in messages:
                        messages.append(message[:1500])
        # Unknown fixed popups: same DOM-based discovery as the legacy detector.
        for text in frame.locator('body *').evaluate_all('''els => els.filter(e => {
            const s=getComputedStyle(e),r=e.getBoundingClientRect(),t=e.innerText?.trim()||'';
            return !e.closest('nav,header,aside,footer,[role=navigation],[role=menu],[role=toolbar],.links-center')
                && r.width>0 && r.height>0 && s.visibility==='visible'
                && s.position==='fixed' && (parseInt(s.zIndex)||0)>=1000 && t.length>0 && t.length<2000
                && ![...e.children].some(c=>c.innerText?.trim()===t);
        }).map(e=>e.innerText.trim())'''):
            if text not in messages:
                messages.append(text)
    return messages


def modal_scopes(page):
    """Find active blocking overlays and their corresponding interactive panels."""
    blocking = False
    scopes = []
    frames = getattr(page, 'frames', None)
    if frames is None:
        return False, []
    overlay_selector = (
        '.ui-widget-overlay, .modal-backdrop, [aria-modal="true"], '
        '[role="dialog"], [role="alertdialog"], [role="listbox"], dialog[open], .ui-dialog, '
        '.notice[role="alertdialog"], [class*="suggestion" i], '
        '[class*="autocomplete" i], [class*="address-popup" i]'
    )
    for frame_index, frame in enumerate(frames):
        try:
            overlays = frame.locator(
                '.ui-widget-overlay, .modal-backdrop, [class*="overlay" i]'
            )
            overlay_count = overlays.count()
            blocking = blocking or any(overlays.nth(i).is_visible() for i in range(overlay_count))
            candidates = frame.locator(overlay_selector)
            for index in range(candidates.count()):
                item = candidates.nth(index)
                if not item.is_visible():
                    continue
                classes = item.get_attribute('class') or ''
                role = item.get_attribute('role') or ''
                if ('overlay' in classes.casefold()
                        and not any(token in classes.casefold() for token in ('suggestion', 'autocomplete', 'address'))):
                    blocking = True
                    continue
                blocking = True
                nested = item.evaluate('''e => !!e.parentElement?.closest(
                    '[aria-modal="true"],[role="dialog"],[role="alertdialog"],dialog[open],.ui-dialog,'+
                    '[role="listbox"],[class*="suggestion" i],[class*="autocomplete" i],[class*="address-popup" i]')''')
                if nested:
                    continue
                # jQuery UI's overlay and dialog are siblings; keep the dialog,
                # never the covered page controls, as the active interaction scope.
                scopes.append((frame_index, frame, item))
        except Error:
            continue
        except AttributeError:
            # Minimal fake pages used by callers without Locator.all().
            continue
    return blocking, scopes


def has_active_modal(page):
    return modal_scopes(page)[0]


def field_for_message(message):
    aliases = {'unit number': 'Unit Number', 'multiple units': 'Unit Number',
               'address 1': 'Address 1', 'street address': 'Address 1', 'zip': 'Zip',
               'postal code': 'Zip', 'email': 'Email Address', 'phone': 'Phone Number',
               'installation date': 'Install Date', 'install date': 'Install Date',
               'move-in date': 'Move Date'}
    if PRIVATE.search(message):
        return None
    return next((field for token, field in aliases.items() if token in message.casefold()), None)


def discover_field(page, field, *, invalid_only=False):
    """Identify actual labels/types at runtime; ambiguous or private controls stay manual."""
    matches = []
    blocking, active = modal_scopes(page)
    roots = active if blocking else [(i, frame, frame.locator('body')) for i, frame in enumerate(page.frames)]
    for _frame_index, frame, root in roots:
        controls = root.locator('input,textarea,select')
        for index in range(controls.count()):
            item = controls.nth(index)
            if not item.is_visible() or not item.is_enabled():
                continue
            info = item.evaluate('''e => ({label:[...e.labels||[]].map(l=>l.innerText.trim()).join(' '),
                aria:e.getAttribute('aria-label')||'',type:e.type,invalid:!e.validity.valid||e.getAttribute('aria-invalid')==='true'})''')
            name = (info['label'] or info['aria']).strip().rstrip(':').casefold()
            if info['type'] in {'password', 'hidden'} or PRIVATE.search(name):
                continue
            equal = name == field.casefold()
            if field == 'Install Date' and info['type'] == 'date':
                equal = True  # Existing installation code uses the unique visible native date control.
            if equal and (not invalid_only or info['invalid']):
                matches.append(item)
    return matches[0] if len(matches) == 1 else None


def observed_stage(page, stage):
    """Only use checkpoints already verified by existing workflow functions."""
    probes = {
        'filling Basic Information': lambda f: f.locator('#ssZipCode:visible'),
        'confirming matched address': lambda f: f.locator('p').filter(has_text=re.compile(r'Address\s*Matched\s*Proceed to the next screen', re.I)).filter(visible=True),
        'qualifying New / Transfer': lambda f: f.get_by_text('Is this a new or transfer customer?', exact=True).filter(visible=True),
        'checking provider availability': lambda f: f.locator('#rts_widget_content tr:visible'),
        'opening internet plans': lambda f: f.locator('.syncbdlmain:visible'),
        'selecting internet offer': lambda f: f.locator('.syncbdlmain:visible'),
        'selecting checkout products': lambda f: f.get_by_text(re.compile(r'^VIDEO$', re.I)).filter(visible=True),
        'setting Broadband Labels': lambda f: f.get_by_text(re.compile(r'Broadband Fact Labels', re.I)).filter(visible=True),
        'selecting equipment': lambda f: f.get_by_text('EQUIPMENT', exact=True).filter(visible=True),
        'qualifying Account Holder': lambda f: f.get_by_text('Account Holder Qualification:', exact=True).filter(visible=True),
        'Step 3 installation and payment': lambda f: f.get_by_text('Installation and Payment:', exact=True).filter(visible=True),
        'Authorization and Submit Order': lambda f: f.get_by_role('button', name=re.compile(r'^\s*Submit Order\s*$')).filter(visible=True),
        'Submit Order': lambda f: f.get_by_role('button', name=re.compile(r'^\s*Submit Order\s*$')).filter(visible=True),
        'Place Order': lambda f: f.get_by_role('button', name='Place Order', exact=True).filter(visible=True),
    }
    if stage not in probes:
        return False
    return any(probes[stage](frame).count() == 1 for frame in page.frames)


def discover_actions(page, order=None, sensitive=None):
    """Return visible controls from active modal scopes, or the current page."""
    found = []
    selector = ('button,a[href],[role="button"],[role="option"],[role="menuitem"],[role="listitem"],'
                '[onclick],li[tabindex],.ui-menu-item,.pac-item,[data-suggestion],'
                'input[type="button"],input[type="submit"],input[type="radio"],'
                'input[type="checkbox"],select,textarea,input:not([type="hidden"]):not([type="button"]):not([type="submit"]):not([type="radio"]):not([type="checkbox"]),'
                '[contenteditable="true"]')
    blocking, active = modal_scopes(page)
    roots = active if blocking else [(i, frame, frame.locator('body')) for i, frame in enumerate(page.frames)]
    for frame_index, frame, root in roots:
        try:
            controls = root.locator(selector)
            for index in range(controls.count()):
                control = controls.nth(index)
                if not control.is_visible():
                    continue
                info = control.evaluate('''e => {
                    const label = [...(e.labels || [])].map(x => x.innerText).join(' ').trim();
                    const text = (e.getAttribute('aria-label') || e.innerText || label || e.getAttribute('title') || e.value || '').trim();
                    return {label:text.replace(/\\s+/g,' '), tag:e.tagName.toLowerCase(), type:(e.type||'').toLowerCase(),
                        editable:e.matches('textarea,select,[contenteditable=true],input:not([type=hidden]):not([type=button]):not([type=submit]):not([type=radio]):not([type=checkbox])')};
                }''')
                label = sanitize(info['label'], order, sensitive, page)
                if not label or PRIVATE.search(label):
                    continue
                field = field_for_message(label)
                if info['editable']:
                    normalized = label.rstrip(':').casefold()
                    field = next((candidate for candidate in FIELDS if candidate.casefold() == normalized), field)
                    if field not in FIELDS or PRIVATE.search(field):
                        continue
                found.append({'label': label[:100], 'enabled': control.is_enabled(),
                              'frame': frame_index, 'index': index,
                              'kind': 'field' if info['editable'] else 'control',
                              'field': field if info['editable'] else None,
                              'tag': info['tag'], 'type': info['type'],
                              'root': root})
        except Error:
            continue
    return found


def select_action(page, options, selected, order=None, sensitive=None):
    """Revalidate and click exactly the uniquely identified confirmed control once."""
    if not selected.isdecimal() or not 1 <= int(selected) <= len(options):
        return False
    choice = options[int(selected) - 1]
    if choice.get('kind') == 'field':
        return False
    if not choice['enabled']:
        return False
    selector = ('button,a[href],[role="button"],[role="option"],[role="menuitem"],[role="listitem"],'
                '[onclick],li[tabindex],.ui-menu-item,.pac-item,[data-suggestion],'
                'input[type="button"],input[type="submit"],input[type="radio"],'
                'input[type="checkbox"],select,textarea,input:not([type="hidden"]):not([type="button"]):not([type="submit"]):not([type="radio"]):not([type="checkbox"]),'
                '[contenteditable="true"]')
    frames = list(page.frames)
    if choice['frame'] >= len(frames):
        return False
    frame = frames[choice['frame']]
    root = choice.get('root')
    controls = root.locator(selector) if root is not None else frame.locator(selector)
    if choice['index'] >= controls.count():
        return False
    control = controls.nth(choice['index'])
    try:
        if (not control.is_visible() or not control.is_enabled()):
            return False
        label = control.evaluate('''e => {
            const text=(e.getAttribute('aria-label')||e.innerText||
                [...(e.labels||[])].map(x=>x.innerText).join(' ')||e.getAttribute('title')||e.value).trim();
            return text.replace(/\\s+/g,' ');
        }''')
        if sanitize(label, order, sensitive, page)[:100] != choice['label']:
            return False
        # Trial click checks stability, visibility, enabled state and hit-target
        # reception; the real click is issued exactly once after fresh checks.
        control.click(timeout=5000, trial=True)
        if not control.is_visible() or not control.is_enabled():
            return False
        current = control.evaluate('''e => (e.getAttribute('aria-label')||e.innerText||
            [...(e.labels||[])].map(x=>x.innerText).join(' ')||e.getAttribute('title')||e.value).trim().replace(/\\s+/g,' ')''')
        if sanitize(current, order, sensitive, page)[:100] != choice['label']:
            return False
        control.click(timeout=5000)
        return True
    except Error:
        return False


def option_line(index, item):
    if item.get('kind') == 'field':
        return f"{index}. Edit field: {item['field']} [enabled]"
    return f"{index}. {item['label']} [{'enabled' if item['enabled'] else 'disabled'}]"


class Controller:
    def __init__(self, page, order, run_id, sensitive=None, *, timeout=900):
        self.page, self.order, self.run_id, self.sensitive = page, order, run_id, sensitive
        self.stage, self.network, self.timeout = 'opening simulator', None, timeout
        self.next_stage = None
        self.requests = []
        self.cancelled = False
        self.watch_task = None
        self.detach_dispatch = None

    def require_scope(self):
        import new
        from run_json_scenarios import EXPECTED_IDS
        current, configured = urlparse(self.page.url), urlparse(new.URL)
        if (os.environ.get('ALLCONNECT_AUTHORIZED_DEMO') != '1'
                or current.scheme != 'https' or current.netloc != configured.netloc
                or configured.netloc != 'lemon-forest-0915c3c1e.6.azurestaticapps.net'
                or self.order.get('Test Case ID') not in EXPECTED_IDS):
            raise RecoveryStopped('MANUAL_INTERVENTION_REQUIRED')

    def check_stop(self):
        import database as db
        run = db.get_run(self.run_id)
        if run['cancel_reason']:
            self.cancelled = True
            raise RecoveryStopped('interrupted', cancelled=True)
        if self.network:
            raise RecoveryStopped(self.network)
        return run

    async def watch_stop(self):
        # Use this worker's Playwright loop. Never access the browser from an API thread.
        from playwright.async_api import BrowserContext
        while True:
            try:
                self.check_stop()
            except RecoveryStopped:
                try:
                    await BrowserContext(self.page.context._impl_obj).close(reason='Automation stopped')
                except Error:
                    pass
                return
            await asyncio.sleep(.2)

    def guard(self):
        state = self.check_stop()['submission_state']
        kind = classify(network=self.network, connected=not self.page.is_closed() and self.page.context.browser.is_connected(), submission=state)
        if kind in FATAL:
            raise RecoveryStopped(kind)

    def attach(self):
        # Each sync_playwright() instance owns a separate connection. Gate dispatch
        # below Page/Frame/Locator so direct evaluate, keyboard and dialog calls
        # share the same stop boundary. Cleanup restores the original method.
        connection = self.page._impl_obj._connection
        name = 'send_message_to_server' if hasattr(connection, 'send_message_to_server') else '_send_message_to_server'
        original = getattr(connection, name)
        def dispatch(owner, method, *args, **kwargs):
            if method not in {'close', 'dispose', '__waitInfo__', 'tracingStop', 'tracingStopChunk'}:
                self.check_stop()
                if method in journal.BROWSER_STEPS:
                    journal.emit(self.run_id, 'browser_step', method)
            return original(owner, method, *args, **kwargs)
        setattr(connection, name, dispatch)
        self.detach_dispatch = lambda: setattr(connection, name, original)
        self.watch_task = self.page._loop.create_task(self.watch_stop())
        import new
        host = urlparse(new.URL).netloc
        def relevant(request):
            return urlparse(request.url).netloc == host and request.resource_type in {'document', 'xhr', 'fetch'}
        def failed(request):
            failure = str(request.failure or '')
            if relevant(request) and 'ERR_ABORTED' not in failure and failure:
                self.network = 'NETWORK_ERROR'
        def response(value):
            if relevant(value.request) and value.status >= 500:
                self.network = 'SERVER_ERROR'
        def dialog(value):
            self.page._simulator_dialog_messages = getattr(self.page, '_simulator_dialog_messages', []) + [value.message]
            value.accept() if value.type == 'alert' else value.dismiss()
        self.page.on('requestfailed', failed)
        self.page.on('response', response)
        self.page.on('dialog', dialog)
        self.page._simulator_dialog_handler_registered = True

    def screenshot(self):
        import new
        target = new.BASE_DIR / 'reports' / f'recovery-{time.time_ns()}.png'
        try:
            target.parent.mkdir(exist_ok=True)
            # Mask text nodes as well as controls; account panels may contain private data.
            self.page.screenshot(path=str(target), timeout=5000, mask=[
                frame.locator('input,textarea,select,canvas,img,[contenteditable=true],body *:not(:has(*))')
                for frame in self.page.frames])
            return target.name
        except Exception:
            return None

    def ask(self, classification, message, field=None, expected=False):
        self.guard()
        self.require_scope()
        message = sanitize(message, self.order, self.sensitive, self.page)
        key = store.create(self.run_id, self.stage, classification, field, message, self.screenshot(), expected)
        self.requests.append(key)
        if expected:
            journal.emit(self.run_id, 'expected_scenario_error')
        journal.emit(self.run_id, 'validation_error' if field else 'manual_intervention_required')
        journal.emit(self.run_id, 'user_input_required')
        journal.emit(self.run_id, 'waiting_for_confirmation')
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            self.guard()
            status, value = store.response(self.run_id, key)
            if status == 'cancelled':
                raise RecoveryStopped(classification, cancelled=True)
            if status == 'confirmed':
                self.require_scope()
                return key, value
            self.page.wait_for_timeout(250)
        store.finish(key, 'stopped')
        raise RecoveryStopped(classification)

    def prompt(self, message):
        self.guard()
        if PRIVATE.search(message):
            message = 'Correct private input directly in Chromium. Type DONE when complete, or cancel.'
        key, value = self.ask('MANUAL_INTERVENTION_REQUIRED', message)
        store.finish(key, 'applied')
        journal.emit(self.run_id, 'resumed')
        return value

    def acknowledge_unit_popup(self, message):
        if not re.search(r'multiple units.*unit number', message, re.I | re.S):
            return
        # Only the observed notice/dialog containing this exact instruction owns its OK.
        candidates = []
        for frame in self.page.frames:
            for modal in frame.locator('[role=dialog],[role=alertdialog],dialog').all():
                if modal.is_visible() and re.search(r'multiple units.*unit number', modal.inner_text(), re.I | re.S):
                    buttons = modal.get_by_role('button', name='OK', exact=True).filter(visible=True)
                    candidates.extend(buttons.all())
        if len(candidates) == 1:
            candidates[0].click(timeout=5000)
        elif candidates:
            raise RecoveryStopped('MANUAL_INTERVENTION_REQUIRED')

    def recover(self, stage, next_stage, error, messages):
        self.guard()
        if isinstance(error, (KeyboardInterrupt, EOFError)):
            raise RecoveryStopped('MANUAL_INTERVENTION_REQUIRED', cancelled=True)
        if isinstance(error, RecoveryStopped):
            raise error
        message = ' | '.join(messages) or sanitize(error or 'Unexpected page layout', self.order, self.sensitive, self.page)
        journal.emit(self.run_id, 'popup_detected', sanitize(message, self.order, self.sensitive, self.page)[:500])
        field = field_for_message(message)
        if not field:
            invalid = [name for name in FIELDS if discover_field(self.page, name, invalid_only=True) is not None]
            field = invalid[0] if len(invalid) == 1 else None
        expected = expected_message(self.order, stage, message) or (
            self.order.get('Test Case ID') == 'A1'
            and bool(getattr(self.page, '_a1_suggestions_verified', False))
            and bool(re.search(r'address not matched|couldn.t match this address|did you mean', message, re.I))
        )
        if re.search(r'temporarily unavailable|service (?:is )?unavailable|internal server error|network (?:error|failure)', message, re.I):
            if expected:
                journal.emit(self.run_id, 'expected_scenario_error')
            self.network = 'NETWORK_ERROR' if 'network' in message.casefold() else 'SERVER_ERROR'
            raise RecoveryStopped(self.network)
        kind = classify(error, message=message, field=field)
        while True:
            self.guard()
            current = self.order.get(field, '') if field else ''
            # Personal/contact/address values remain in Chromium even in synthetic runs.
            instruction = (f'The simulator could not validate {field}. Enter its corrected synthetic value.'
                           if field else 'Inspect the simulator error in Chromium. Complete this stage manually, then type DONE.')
            options = discover_actions(self.page, self.order, self.sensitive) if not field else []
            if not field:
                listing = '\n'.join(option_line(i, item) for i, item in enumerate(options, 1))
                journal.emit(self.run_id, 'navigation_options', sanitize(listing, self.order, self.sensitive, self.page))
                instruction = (f'Stage: {stage}. Failure: {sanitize(message, self.order, self.sensitive, self.page)}\n'
                               + (listing if listing else 'No actionable controls are visible.')
                               + '\nChoose an option number, REFRESH, MANUAL, STOP or CANCEL.')
            key, value = self.ask(kind, instruction, field, expected)
            try:
                if field:
                    value = validate(field, value)
                    target = discover_field(self.page, field)
                    if target is None:
                        raise ValueError('Field layout is not uniquely verifiable; use manual correction.')
                    expect(target).to_be_visible(timeout=5000)
                    expect(target).to_be_enabled(timeout=5000)
                    if target.evaluate('e=>e.tagName') == 'SELECT':
                        target.select_option(value=value)
                    else:
                        expect(target).to_be_editable(timeout=5000)
                        target.fill('')
                        expect(target).to_have_value('')
                        target.fill(value)
                    expect(target).to_have_value(value)
                    target.press('Escape')
                    target.press('Tab')
                    expect(discover_field(self.page, field)).to_have_value(value)
                    if not target.evaluate('e=>e.checkValidity()'):
                        raise ValueError('Corrected field did not pass browser validation.')
                    store.finish(key, 'applied', {'field': field, 'original': current, 'confirmed': value})
                    journal.emit(self.run_id, 'correction_applied')
                    self.order[field] = value
                    self.guard()
                    options = discover_actions(self.page, self.order, self.sensitive)
                    listing = '\n'.join(option_line(i, item) for i, item in enumerate(options, 1))
                    journal.emit(self.run_id, 'navigation_options', sanitize(listing, self.order, self.sensitive, self.page))
                    key, value = self.ask('MANUAL_INTERVENTION_REQUIRED',
                        f'Stage: {stage}. Correction applied. Select the next control:\n'
                        + (listing if listing else 'No actionable controls are visible.')
                        + '\nChoose an option number, REFRESH, MANUAL, STOP or CANCEL.')
                elif value.strip().upper() not in {'DONE', 'MANUAL'}:
                    if value.strip().upper() not in {'REFRESH'} and not value.strip().isdecimal():
                        raise ValueError('Choose a listed action, REFRESH, MANUAL, STOP or CANCEL.')
                if value.strip().upper() == 'REFRESH':
                    store.finish(key, 'failed')
                    continue
                if value.strip().upper() == 'MANUAL':
                    store.finish(key, 'failed')
                    key, value = self.ask(kind, 'Complete the stage manually in Chromium, then type DONE.')
                    if value.strip().upper() != 'DONE':
                        raise ValueError('Type DONE only after manual correction and navigation.')
                elif value.strip().upper() not in {'DONE', 'MANUAL'}:
                    # Use the exact options shown before the operator responded.
                    # select_action revalidates that captured control against the
                    # live DOM; a changed/replaced control yields a refreshed prompt.
                    journal.emit(self.run_id, 'button_selected', value.strip())
                    choice = options[int(value.strip()) - 1] if value.strip().isdecimal() and 1 <= int(value.strip()) <= len(options) else None
                    if choice and choice.get('kind') == 'field':
                        store.finish(key, 'verified', {'selected_field': choice['field']})
                        field, kind = choice['field'], 'USER_CORRECTABLE_ERROR'
                        continue
                    if select_action(self.page, options, value.strip(), self.order, self.sensitive):
                        journal.emit(self.run_id, 'button_clicked', sanitize(options[int(value.strip()) - 1]['label'], self.order, self.sensitive, self.page))
                    else:
                        store.finish(key, 'failed')
                        journal.emit(self.run_id, 'navigation_failed', 'stale or blocked control')
                        continue
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    self.guard()
                    if next_stage and observed_stage(self.page, next_stage) and not collect_messages(self.page, invalid=False):
                        store.finish(key, 'verified')
                        journal.emit(self.run_id, 'navigation_verified')
                        journal.emit(self.run_id, 'resumed')
                        return
                    self.page.wait_for_timeout(100)
                raise ValueError('Next stage was not verified. Refresh the available controls or use MANUAL.')
            except (ValueError, AssertionError, Error):
                store.finish(key, 'failed')
                # A failed action is never repeated; the next prompt is based on a fresh page inspection.
                field, kind = None, 'MANUAL_INTERVENTION_REQUIRED'
                options = discover_actions(self.page, self.order, self.sensitive)
                journal.emit(self.run_id, 'navigation_options', sanitize('\n'.join(item['label'] for item in options), self.order, self.sensitive, self.page))
                lines = [option_line(i, item) for i, item in enumerate(options, 1)]
                key, value = self.ask(kind, f"Stage: {stage}. Failure: navigation was not verified.\n"
                                      + ('\n'.join(lines) if lines else 'No actionable controls are visible.')
                                      + '\nEnter an option number, REFRESH, MANUAL, STOP or CANCEL.')

    def run_stage(self, stage, action, next_stage):
        self.stage = stage
        self.next_stage = next_stage
        # Placement legitimately starts in attempting state; its guarded implementation owns it.
        if stage != 'Place Order':
            self.guard()
        import new
        from api_client import ApiError
        self.check_stop()
        self.require_scope()
        try:
            action()
            self.check_stop()
            if stage in {'Submit Order', 'Place Order'}:
                return  # These actions verify the summary or persist the Close Call confirmation.
            messages = collect_messages(self.page, invalid=False)
            if not messages and (next_stage is None or observed_stage(self.page, next_stage)):
                return
            error = ValueError('Stage checkpoint was not verified.')
        except (RecoveryStopped, new.ProviderSelectionCancelled, new.ProviderCheckoutUnsupported):
            raise
        except ApiError:
            raise RecoveryStopped('NETWORK_ERROR') from None
        except Exception as caught:
            error = caught
            self.guard()
            messages = collect_messages(self.page)
        if stage in {'Authorization and Submit Order', 'Submit Order'}:
            # Never let an operator advance around the tracked one-shot submit/authorization path.
            self.guard()
            key, value = self.ask('MANUAL_INTERVENTION_REQUIRED',
                                  'Restore the authorization page without submitting. Type DONE to verify.')
            self.require_scope()
            if value.strip().upper() != 'DONE' or not observed_stage(self.page, 'Submit Order'):
                raise RecoveryStopped('MANUAL_INTERVENTION_REQUIRED')
            store.finish(key, 'verified')
            journal.emit(self.run_id, 'resumed')
            self.guard()
            action()
            return
        self.recover(stage, next_stage, error, messages)

    def close(self):
        if self.detach_dispatch:
            self.detach_dispatch()
        if self.watch_task:
            self.watch_task.cancel()
        for key in self.requests:
            row = store.get(self.run_id, key)
            if row and row['status'] in {'pending', 'confirmed'}:
                store.finish(key, 'stopped')
