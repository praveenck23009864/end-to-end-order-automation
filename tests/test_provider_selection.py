import json
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from playwright.sync_api import sync_playwright
from fastapi.testclient import TestClient

import api
import database
import new
import run_json_scenarios


def test_extracts_visible_provider_plan_speed_price_and_availability():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content('''
              <article class="syncbdlmain"><img alt="15506401">
                <div class="productTitle">300 Mbps Plan</div><div class="price">$45.00/mo</div>
              </article>
              <article class="syncbdlmain"><img alt="15501641">
                <div class="productTitle">500 Mbps Plan</div><div class="price">$55.00/mo</div>
                <span>Not Available</span>
              </article>
            ''')
            plans = new.extract_available_plans(page)
            assert plans[0]["provider"] == "ProviderVZ"
            assert plans[0]["speed"] == "300 Mbps"
            assert plans[0]["price"] == "$45.00"
            assert plans[0]["availability"] == "Available"
            assert plans[1]["provider"] == "ProviderXX"
            assert plans[1]["availability"] == "Unavailable"
        finally:
            browser.close()


def test_invalid_selection_retries_then_confirms_price_difference():
    options = [{"provider": "ProviderXX", "provider_id": "15501641",
                "plan": "300 Mbps Plan", "speed": "300 Mbps", "price": "$55.00",
                "availability": "Available"}]
    answers = iter(["0", "9", "1", "YES"])
    output = []
    selected, differences = new.choose_available_plan(
        options, {"provider": "ProviderXX", "plan": "500 Mbps Plan", "price": "50.00"},
        input_fn=lambda _prompt: next(answers), output_fn=output.append,
    )
    assert selected["plan"] == "300 Mbps Plan"
    assert any("Price: $50.00 -> $55.00" == value for value in differences)
    assert any("Invalid selection" in line for line in output)


def test_operator_cancellation_does_not_confirm_replacement():
    options = [{"provider": "ProviderXX", "provider_id": "15501641",
                "plan": "300 Mbps", "price": "$55.00", "availability": "Available"}]
    with pytest.raises(new.ProviderSelectionCancelled):
        new.choose_available_plan(options, {"provider": "ProviderXX", "plan": "500 Mbps", "price": "50"},
                                  input_fn=lambda _prompt: "C", output_fn=lambda *_: None)
    answers = iter(["1", "no"])
    with pytest.raises(new.ProviderSelectionCancelled):
        new.choose_available_plan(options, {"provider": "ProviderXX", "plan": "500 Mbps", "price": "50"},
                                  input_fn=lambda _prompt: next(answers), output_fn=lambda *_: None)


def test_unavailable_provider_records_choice_then_blocks_unsupported_checkout(tmp_path, monkeypatch):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content('''<article class="syncbdlmain"><img alt="15506401">
              <div class="productTitle">300 Mbps Plan</div><div class="price">$45.00</div></article>''')
            page._run_id = str(uuid4())
            order = {"Provider": "ProviderXX", "Provider ID": "15501641",
                     "Plan": "500 Mbps Plan", "Base Price": "50.00"}
            monkeypatch.setattr(new, "capture_provider_options_screenshot", lambda _page: tmp_path / "A3-error.png")
            monkeypatch.setattr(new, "_provider_event", lambda *_args, **_kwargs: None)
            recorded = []
            monkeypatch.setattr("api_client.record_plan_replacement", lambda *a, **kw: recorded.append((a, kw)))
            answers = iter(["1", "YES"])
            with patch("builtins.input", side_effect=lambda _prompt: next(answers)):
                with pytest.raises(new.ProviderCheckoutUnsupported, match="BLOCKED"):
                    new.select_internet_offer(page, order)
            assert recorded and recorded[0][1]["provider"] == "ProviderVZ"
            assert order["Provider"] == "ProviderXX"
            assert not page.locator("#checkoutContent").count()
        finally:
            browser.close()


def test_confirmed_replacement_api_preserves_original_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "replacement.db")
    database.init_db()
    order_id, run_id = "95", str(uuid4())
    order = {"Customer ID": order_id, "Provider": "ProviderXX", "Provider ID": "15501641",
             "Plan": "500 Mbps Plan", "Base Price": "50.00"}
    database.import_orders({order_id: order})
    database.start_run(order_id, run_id)
    token = "d" * 64
    api.app.state.api_token = token
    monkeypatch.setattr(api, "get_api_token", lambda: token)
    with TestClient(api.app) as client:
        observed = client.post(f"/runs/{run_id}/provider-observation", headers={"Authorization": f"Bearer {token}"}, json={
            "case_id": "A3", "expected_status": "PASS",
        })
        assert observed.status_code == 201
        client.post(f"/runs/{run_id}/provider-observation", headers={"Authorization": f"Bearer {token}"}, json={
            "case_id": "A3", "expected_status": "FAIL",
        })
        assert client.get(f"/runs/{run_id}/provider-observation", headers={"Authorization": f"Bearer {token}"}).json()["expected_status"] == "PASS"
        response = client.post(f"/runs/{run_id}/plan-replacement", headers={"Authorization": f"Bearer {token}"}, json={
            "provider": "ProviderXX", "provider_id": "15501641", "plan": "300 Mbps Plan",
            "price": "$55.00", "confirmed": True,
        })
        assert response.status_code == 201
        assert response.json()["differences"]
        assert client.get(f"/runs/{run_id}/plan-replacement", headers={"Authorization": f"Bearer {token}"}).status_code == 200
        duplicate = client.post(f"/runs/{run_id}/plan-replacement", headers={"Authorization": f"Bearer {token}"}, json={
            "provider": "ProviderXX", "provider_id": "15501641", "plan": "300 Mbps Plan",
            "price": "$55.00", "confirmed": True,
        })
        assert duplicate.status_code == 409
    with database.connection() as con:
        stored = json.loads(con.execute("SELECT order_snapshot FROM runs WHERE id=?", (run_id,)).fetchone()[0])
    assert stored["Plan"] == "500 Mbps Plan"
    assert database.get_plan_replacement(run_id)["selected_plan"] == "300 Mbps Plan"


def test_confirmed_supported_replacement_resumes_at_checkout(tmp_path, monkeypatch):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content('''
              <article class="syncbdlmain"><img alt="15501641">
                <div class="productTitle">300 Mbps Replacement</div><div class="price">$55.00</div>
                <button onclick="document.querySelector('#details').hidden=false">View Details</button>
              </article>
              <section id="details" hidden><div id="product_name">300 Mbps Replacement</div>
                <div id="product_basePriceInfo">$55.00</div>
                <button id="add" onclick="document.querySelector('#checkoutContent').style.display='block'">Add to Order and Checkout</button>
              </section>
              <iframe id="checkoutContent" style="display:none"></iframe>
            ''')
            page._run_id = str(uuid4())
            order = {"Provider": "ProviderXX", "Provider ID": "15501641",
                     "Plan": "500 Mbps Original", "Base Price": "50.00"}
            monkeypatch.setattr(new, "capture_provider_options_screenshot", lambda _page: tmp_path / "A4-error.png")
            monkeypatch.setattr(new, "_provider_event", lambda *_args, **_kwargs: None)
            recorded = []
            monkeypatch.setattr("api_client.record_plan_replacement", lambda *a, **kw: recorded.append(kw))
            answers = iter(["1", "YES"])
            with patch("builtins.input", side_effect=lambda _prompt: next(answers)):
                new.select_internet_offer(page, order)
            assert page.locator("#checkoutContent").is_visible()
            assert order["Plan"] == "300 Mbps Replacement"
            assert order["Base Price"] == "55.00"
            assert len(recorded) == 1 and recorded[0]["confirmed"] is True
        finally:
            browser.close()


def test_a3_expected_result_is_separate_from_recovery_status():
    row = run_json_scenarios.make_row("A3", {}, {}, "PASS", "ProviderXX unavailable", "")
    assert row["expected_provider_unavailability_status"] == ""
    assert row["provider_recovery_status"] == ""
