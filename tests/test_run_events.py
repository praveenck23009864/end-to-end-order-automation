import asyncio
import json
from pathlib import Path
from fastapi.testclient import TestClient
import pytest
from playwright.sync_api import sync_playwright

from run_events import RunEventHub
import api
import database
import run_from_api


def test_threadsafe_event_delivery_and_disconnect_cleanup():
    hub = RunEventHub()
    loop = asyncio.new_event_loop()
    queue = asyncio.Queue(maxsize=2)
    hub.subscribe("r1", loop, queue)
    hub.publish("r1", {"type": "progress", "stage": "Credit Check"})
    loop.call_soon(loop.stop)
    loop.run_forever()
    assert queue.get_nowait()["stage"] == "Credit Check"
    hub.unsubscribe("r1", loop, queue)
    assert not hub._subscribers
    loop.close()


def test_websocket_requires_token_and_sends_run_snapshot(monkeypatch):
    api.app.state.api_token = "a" * 64
    monkeypatch.setattr(api, "get_api_token", lambda: "a" * 64)
    monkeypatch.setattr(database, "init_db", lambda: None)
    monkeypatch.setattr(database, "check_stored_protection", lambda: None)
    monkeypatch.setattr(database, "get_run", lambda run_id: {"id": run_id, "status": "running", "stage": "Credit Check"})
    with TestClient(api.app) as client:
        try:
            with client.websocket_connect("/ws/runs/run-1?token=wrong"):
                assert False, "unauthorized websocket connected"
        except Exception:
            pass
        with client.websocket_connect("/ws/runs/run-1?token=" + "a" * 64) as socket:
            assert socket.receive_json() == {"type": "snapshot", "status": "running", "stage": "Credit Check"}


def test_websocket_error_screenshot_progress_reconnect_and_confirmation(tmp_path, monkeypatch):
    token = "b" * 64
    api.app.state.api_token = token
    monkeypatch.setattr(api, "get_api_token", lambda: token)
    monkeypatch.setattr(database, "init_db", lambda: None)
    monkeypatch.setattr(database, "check_stored_protection", lambda: None)
    monkeypatch.setattr(database, "get_run", lambda run_id: {"id": run_id, "status": "running", "stage": "Credit Check"})
    screenshot_dir = tmp_path / "reports"
    screenshot_dir.mkdir()
    screenshot = screenshot_dir / "K4-error-123.png"
    screenshot.write_bytes(b"synthetic-png")
    monkeypatch.setattr(api, "__file__", str(tmp_path / "api.py"))
    monkeypatch.setattr(run_from_api, "capture_case_error", lambda *_: str(screenshot))
    with sync_playwright() as playwright, TestClient(api.app) as client:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content('<iframe id="checkoutContent"></iframe>')
        page.frames[1].set_content('<div class="notice-overlay"><div class="notice" role="alertdialog"><p>We could not verify identity.</p><input class="cbtn"></div></div>')
        page._run_id = "run-synthetic"
        try:
            with client.websocket_connect(f"/ws/runs/run-synthetic?token={token}") as socket:
                assert socket.receive_json()["type"] == "snapshot"
                from run_events import hub
                hub.publish("run-synthetic", {"type": "progress", "stage": "Credit Check", "step": 10, "total_steps": 13})
                assert socket.receive_json()["type"] == "progress"
                with pytest.raises(Exception, match="Simulator reported"):
                    run_from_api.detect_simulator_errors(page, {"Test Case ID": "K4"}, "Credit Check")
                error = socket.receive_json()
                assert error["type"] == "simulator_error"
                assert error["message"] == "We could not verify identity."
                ref = error["screenshot_ref"]
                response = client.get(f"/runs/run-synthetic/screenshots/{ref}", headers={"Authorization": f"Bearer {token}"})
                assert response.content == b"synthetic-png"
                hub.publish("run-synthetic", {"type": "order_confirmed", "provider_order_id": "SYNTH-ORDER-1"})
                assert socket.receive_json() == {"type": "order_confirmed", "provider_order_id": "SYNTH-ORDER-1"}
            with client.websocket_connect(f"/ws/runs/run-synthetic?token={token}") as socket:
                assert socket.receive_json()["type"] == "snapshot"
        finally:
            browser.close()
