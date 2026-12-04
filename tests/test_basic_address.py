from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

import new


@pytest.fixture
def page():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content('<label>Address 1<input id="address1" value="Existing address"></label>')
        try:
            yield page
        finally:
            browser.close()


@pytest.mark.parametrize("address", ["159 Test Avenue", "42 Other Road"])
def test_fill_replaces_existing_value_and_ignores_cursor_position(page, address):
    field = new.control(page, "Address 1")
    field.evaluate("e => { e.focus(); e.setSelectionRange(2, 2); }")
    new._verify_basic_address(page, address, fill=True)
    assert field.input_value() == address


def test_autocomplete_change_on_blur_is_cleared_and_retried(page):
    page.evaluate('''() => {
        window.changed = false;
        address1.addEventListener('blur', () => {
            if (!window.changed) { window.changed = true; address1.value = 'Suggestion'; }
        });
    }''')
    new._verify_basic_address(page, "42 Other Road", fill=True)
    assert page.evaluate("window.changed")
    assert new.control(page, "Address 1").input_value() == "42 Other Road"


def test_re_resolves_field_after_javascript_replacement(page):
    page.evaluate('''() => address1.addEventListener('input', function () {
        if (this.value) {
            const replacement = this.cloneNode();
            replacement.value = 'Stale render';
            this.replaceWith(replacement);
        }
    })''')
    new._verify_basic_address(page, "42 Other Road", fill=True)
    assert new.control(page, "Address 1").input_value() == "42 Other Road"


def test_basic_information_rechecks_after_remaining_fields(page, monkeypatch):
    page.set_content('''<input id="ssZipCode"><label>Address 1<input id="address1"></label>
        <label>City<input id="city" oninput="address1.value='Unexpected change'"></label>''')
    monkeypatch.setattr(new, "BASIC_FIELDS", ("Address 1", "City"))
    monkeypatch.setattr(new, "human_fill", lambda field, value: field.fill(value))
    monkeypatch.setattr(new, "navigate_safely", lambda *args: None)
    order = {"Address 1": "42 Other Road", "City": "Test City", "Zip": "99901",
             "Call ID": "", "Moving?": "No"}
    new.fill_basic_information(page, order, expect_advance=False)
    assert new.control(page, "Address 1").input_value() == order["Address 1"]
    assert new.control(page, "City").input_value() == order["City"]


def test_persistent_interference_stops_after_three_attempts_with_masked_screenshot(page, monkeypatch, tmp_path):
    monkeypatch.setattr(new, "BASE_DIR", tmp_path)
    page.evaluate('''() => {
        window.entries = 0;
        address1.addEventListener('input', () => {
            if (address1.value) { window.entries++; address1.value = 'Changed'; }
        });
    }''')
    captured = []
    screenshot = page.screenshot
    def capture(**kwargs):
        captured.append(kwargs)
        return screenshot(**kwargs)
    monkeypatch.setattr(page, "screenshot", capture)
    with pytest.raises(new.BrowserWorkflowError, match="'Address 1'.*3 attempts") as error:
        new._verify_basic_address(page, "42 Other Road", fill=True)
    assert "42 Other Road" not in str(error.value)
    assert page.evaluate("window.entries") == 3
    assert len(captured) == 1 and captured[0]["mask"]
    assert Path(captured[0]["path"]).is_file()
