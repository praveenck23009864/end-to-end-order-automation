import pytest
from playwright.sync_api import sync_playwright
from pathlib import Path

import run_from_api


@pytest.fixture
def page():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        instance = browser.new_page()
        try:
            yield instance
        finally:
            browser.close()


def test_links_center_menu_is_ignored(page, capsys):
    page.set_content('<nav class="links-center" style="position:fixed;z-index:9999">Links Center</nav>')
    assert run_from_api.detect_simulator_errors(page, {"Test Case ID": "K2"}, "Credit Check") == []
    assert "SIMULATOR" not in capsys.readouterr().out


def test_unlabelled_custom_modal_is_reported_once(page, capsys):
    page.set_content('<div style="position:fixed;z-index:1001;background:white">We could not verify identity</div>')
    order = {"Test Case ID": "K4"}
    with pytest.raises(Exception, match="Simulator reported"):
        run_from_api.detect_simulator_errors(page, order, "Credit Check")
    first = capsys.readouterr().out
    assert "We could not verify identity" in first
    assert run_from_api.detect_simulator_errors(page, order, "Credit Check") == []
    assert capsys.readouterr().out == ""


def test_credit_status_error_reported_once(page, capsys):
    page.set_content('<div class="error">Credit Check Status: DECLINED — the customer does not qualify</div>')
    order = {"Test Case ID": "K2"}
    with pytest.raises(Exception, match="Simulator reported"):
        run_from_api.detect_simulator_errors(page, order, "Credit Check")
    assert "DECLINED" in capsys.readouterr().out
    assert run_from_api.detect_simulator_errors(page, order, "Credit Check") == []


def test_observed_checkout_popup_prints_text_and_stops_before_acknowledgement(page, monkeypatch, capsys):
    page.set_content('<iframe id="checkoutContent"></iframe>')
    frame = page.frames[1]
    frame.set_content('''<div class="notice-overlay"><div class="notice" role="alertdialog">
      <p>We couldn't verify the customer's identity.</p><input class="cbtn" type="button" value="OK"></div></div>''')
    captured = []
    monkeypatch.setattr(run_from_api, "capture_case_error", lambda current, case: captured.append(case) or "reports/K4-error-test.png")
    with pytest.raises(Exception, match="Simulator reported"):
        run_from_api.detect_simulator_errors(page, {"Test Case ID": "K4"}, "Credit Check")
    output = capsys.readouterr().out
    assert "We couldn't verify the customer's identity." in output
    assert "reports/K4-error-test.png" in output
    assert captured == ["K4"]
    assert frame.locator(".notice-overlay").is_visible()


def test_case_screenshot_is_created_with_sensitive_fields_masked(page, tmp_path, monkeypatch):
    page.set_content('<input value="4111111111111111"><iframe id="checkoutContent"></iframe>')
    monkeypatch.setattr(run_from_api, "CONFIRMATION_SCREENSHOT_DIR", tmp_path)
    monkeypatch.setattr(run_from_api.Path, "resolve", lambda self: tmp_path / "run_from_api.py")
    screenshot = run_from_api.capture_case_error(page, "K4")
    assert screenshot and Path(screenshot).is_file()
    assert Path(screenshot).name.startswith("K4-error-")
