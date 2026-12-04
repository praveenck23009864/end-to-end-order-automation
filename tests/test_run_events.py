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


@pytest.fixture
def journal_client(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "ws.db")
    monkeypatch.setattr(api, "get_api_token", lambda: "a" * 64)
    with TestClient(api.app) as client:
        database.import_orders({"1": {"Customer ID": "1", "Test Case ID": "A2"}})
        database.start_run("1", "run-1")
        yield client


def test_websocket_requires_token_and_sends_run_snapshot(journal_client):
    from starlette.websockets import WebSocketDisconnect
    headers = {"Authorization": "Bearer " + "a" * 64}
    with pytest.raises((WebSocketDisconnect, RuntimeError)) as error:
        with journal_client.websocket_connect("/ws/runs/run-1", headers={"Authorization": "Bearer wrong"}):
            pytest.fail("Invalid bearer accepted")
    with journal_client.websocket_connect("/ws/runs/run-1", headers=headers) as socket:
        snap = socket.receive_json()
        assert snap["case_id"] == "A2" and snap["percent"] == 0
        event = socket.receive_json()
        assert event["type"] == "started"
    assert journal_client.post("/runs/run-1/cancel").status_code == 401
    result = journal_client.post("/runs/run-1/cancel", headers=headers).json()
    assert result["status"] == "CANCELLED_BY_USER"
    with journal_client.websocket_connect(f"/ws/runs/run-1?after={event['id']}", headers=headers) as socket:
        assert socket.receive_json()["stopped"]
        replay = [socket.receive_json() for _ in range(3)]
        assert [e["type"] for e in replay] == ["cancellation_requested", "stopped", "result"]
        assert len({e["id"] for e in replay}) == 3


def test_monitor_reconnect_skips_duplicates_and_recovers_terminal_history(journal_client):
    import monitor_websocket as monitor
    import run_journal as journal
    events = journal.history("run-1", 0)
    snapshot = journal.current("run-1")
    database.request_cancel("run-1")
    final = journal.current("run-1")
    replay = journal.history("run-1", 0)
    connections = iter([[snapshot, events[0]], [final, *replay]])
    urls, output = [], []
    class Socket:
        def __init__(self, values):
            self.values = iter(values)
        def recv(self):
            value = next(self.values, None)
            return json.dumps(value) if value else ""
        def close(self):
            pass
    def connect(url, header, timeout):
        urls.append(url)
        assert header == ["Authorization: Bearer fixture"]
        return Socket(next(connections))
    monitor.monitor_run("run-1", "fixture", connector=connect, output=output.append, sleep=lambda _: None, max_retries=2)
    assert urls[-1].endswith("after=" + str(events[0]["id"]))
    assert sum(" | started | " in line for line in output) == 1
    assert sum(" | result | " in line for line in output) == 1
