import run_json_scenarios as runner


def test_supplied_fixtures_validate_all_61_cases_and_a2_omission():
    payloads, reference = runner.load_and_validate()
    assert len(payloads) == len(reference) == 61
    assert payloads["A2"]["Unit Number"] == ""
    assert payloads["A1"]["Call ID"] == "9000000001"


def test_category_selection_is_case_insensitive_and_complete():
    payloads, reference = runner.load_and_validate()
    selected = runner.selected_cases(payloads, reference, category="a")
    assert selected == ["A1", "A2", "A3", "A4", "A5"]


def test_execute_request_is_classified_blocked_without_browser(monkeypatch):
    import run_from_api

    def unavailable():
        raise RuntimeError("Browser unavailable")

    monkeypatch.setattr(run_from_api, "sync_playwright", unavailable)
    captured = {}
    monkeypatch.setattr(runner, "write_reports", lambda rows, mode: captured.update(rows=rows, mode=mode))
    assert runner.main(["--case", "A1", "--execute"]) == 2
    assert len(captured["rows"]) == 61
    assert captured["rows"][0]["final_status"] == "BLOCKED"
    assert captured["mode"] == "execution-request"
