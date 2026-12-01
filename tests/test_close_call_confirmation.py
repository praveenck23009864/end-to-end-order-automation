import pytest
from playwright.sync_api import sync_playwright

from run_from_api import extract_close_call


def test_extracts_dynamic_order_id_and_plan():
    assert extract_close_call(
        "Thank you. Today you ordered 500 Mbps (1-YEAR PRICING) and your order ID is 00123456789",
        "500 Mbps (1-YEAR PRICING)",
    ) == ("00123456789", "500 Mbps (1-YEAR PRICING)")


@pytest.mark.parametrize("message", [
    "Today you ordered 500 Mbps and your order ID is ",
    "Today you ordered 300 Mbps and your order ID is 123456",
])
def test_rejects_missing_id_or_wrong_plan(message):
    with pytest.raises(ValueError):
        extract_close_call(message, "500 Mbps")


def test_extracts_visible_confirmation_from_mock_page():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content("<h1>Close Call</h1><p>Today you ordered 500 Mbps and your order ID is 000123</p>")
            message = page.get_by_text("Today you ordered", exact=False).inner_text()
            assert extract_close_call(message, "500 Mbps") == ("000123", "500 Mbps")
        finally:
            browser.close()
