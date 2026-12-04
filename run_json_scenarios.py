"""Run selected synthetic order scenarios and report observed checkpoints."""
from __future__ import annotations

import argparse
import csv
import html as html_utils
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PAYLOAD_PATH = ROOT / "providerxx_61_sample_order_payloads.json"
REFERENCE_PATH = ROOT / "provider_xx_61_test_scenarios.json"
REPORT_DIR = ROOT / "reports"
EXPECTED_IDS = {
    *(f"A{i}" for i in range(1, 6)), *(f"P{i}" for i in range(1, 16)),
    *(f"I{i}" for i in range(1, 4)), *(f"C{i}" for i in range(1, 6)),
    *(f"K{i}" for i in range(1, 22)), *(f"T{i}" for i in range(1, 8)),
    *(f"S{i}" for i in range(1, 6)),
}
SENSITIVE_KEY = re.compile(
    r"ssn|social.?security|dob|date.?of.?birth|card.?number|cvv|cvc|security.?code|"
    r"expiry|expiration|jwe|token|encrypted|private.?key|password", re.I
)
FIELD_MAP = {"service_zip_code": "Zip"}


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _contains_sensitive_key(value):
    if isinstance(value, dict):
        return any(SENSITIVE_KEY.search(str(key)) or _contains_sensitive_key(item)
                   for key, item in value.items())
    if isinstance(value, list):
        return any(_contains_sensitive_key(item) for item in value)
    return False


def load_and_validate():
    payload_rows = _read_json(PAYLOAD_PATH)
    reference = _read_json(REFERENCE_PATH)
    if not isinstance(payload_rows, list):
        raise ValueError("Order payload fixture must be a JSON array.")
    scenarios = reference.get("scenarios") if isinstance(reference, dict) else None
    if not isinstance(scenarios, list):
        raise ValueError("Scenario reference must contain a scenarios array.")
    payloads = {}
    for row in payload_rows:
        if not isinstance(row, dict):
            raise ValueError("Each order payload must be an object.")
        case = row.get("Test Case ID")
        if not isinstance(case, str) or case in payloads:
            raise ValueError("Missing or duplicate Test Case ID in payload JSON.")
        if _contains_sensitive_key(row):
            raise ValueError(f"Sensitive field name present in payload for {case}.")
        call_id = row.get("Call ID")
        if not isinstance(call_id, str) or not re.fullmatch(r"[0-9]{10}", call_id):
            raise ValueError(f"{case} must have a 10-digit string Call ID.")
        if not isinstance(row.get("Lead ID"), str) or not row["Lead ID"].strip():
            raise ValueError(f"{case} is missing its Lead ID string.")
        required = ("First Name", "Last Name", "Address 1", "City", "State", "Zip",
                    "Provider", "Provider ID", "Plan", "Installation Type")
        missing = [key for key in required if not isinstance(row.get(key), str) or not row[key].strip()]
        if missing:
            raise ValueError(f"{case} has blank required fields: {', '.join(missing)}")
        if case == "A2" and row.get("Unit Number") != "":
            raise ValueError("A2 must preserve its intentionally missing apartment unit.")
        payloads[case] = row
    reference_by_id = {}
    for scenario in scenarios:
        case = scenario.get("test_case_id")
        if not isinstance(case, str) or case in reference_by_id:
            raise ValueError("Missing or duplicate test_case_id in scenario reference.")
        reference_by_id[case] = scenario
    if set(payloads) != EXPECTED_IDS or set(reference_by_id) != EXPECTED_IDS:
        raise ValueError("Payload and scenario reference must each contain exactly A1-S5 (61 cases).")
    for case, scenario in reference_by_id.items():
        row = payloads[case]
        td = scenario.get("test_data", {})
        if row.get("Test Scenario ID") != scenario.get("scenario_id"):
            raise ValueError(f"{case} scenario ID mismatch.")
        if row.get("Test Scenario Expected Behavior") != scenario.get("expected_behavior"):
            raise ValueError(f"{case} expected behavior mismatch.")
        if bool(row.get("Secure Input Required")) != bool(scenario.get("execution", {}).get("secure_input_required")):
            raise ValueError(f"{case} secure-input requirement mismatch.")
        trigger_field = td.get("trigger_field")
        if trigger_field == "service_zip_code" and row.get("Zip") != td.get("trigger_value"):
            raise ValueError(f"{case} ZIP trigger does not match reference value.")
        if case.startswith("K") and trigger_field in FIELD_MAP:
            raise ValueError(f"{case} sensitive trigger must not be a stored order field.")
    return payloads, reference_by_id


def scenario_error_context(order, references=None):
    """Explain configured simulator conditions without exposing secure inputs."""
    if references is None:
        references = {s["test_case_id"]: s for s in _read_json(REFERENCE_PATH)["scenarios"]}
    fields = {"service_zip_code": "Zip", "first_name": "First Name", "last_name": "Last Name"}
    messages = []
    for case, scenario in references.items():
        data = scenario["test_data"]
        field = fields.get(data["trigger_field"])
        if field:
            if str(order.get(field, "")).strip().casefold() != str(data["trigger_value"]).casefold():
                continue
            if case == "A5" and not re.match(r"^p[. ]*o[. ]*box", str(order.get("Address 1", "")), re.I):
                continue
            if case == "A2" and str(order.get("Unit Number", "")).strip():
                continue
            source = f"{field}={data['trigger_value']}"
        elif case == order.get("Test Case ID"):
            source = "secure runtime trigger unverified"
        else:
            continue
        messages.append(f"{case} ({source}), expected at {scenario['checkpoint']}: {scenario['expected_behavior']}")
    return " | ".join(messages)


def scenario_diagnostic(order, stage, error, *, observed=None, references=None):
    """Build one safe failure diagnostic shared by all workflow entrypoints."""
    if references is None:
        references = {s["test_case_id"]: s for s in _read_json(REFERENCE_PATH)["scenarios"]}
    case_id = str(order.get("Test Case ID", "")).strip().upper()
    scenario = references.get(case_id, {})
    data = scenario.get("test_data", {})
    field = data.get("trigger_field", "unknown")
    secure = bool(scenario.get("execution", {}).get("secure_input_required")) or bool(SENSITIVE_KEY.search(str(field)))
    value = "[masked secure input]" if secure else str(data.get("trigger_value", ""))
    message = str(observed or error or "No observed error message.").splitlines()[0][:500]
    expected_stage = scenario.get("checkpoint", "unknown")
    expected = scenario.get("expected_behavior", "unknown")
    classification = "EXPECTED SIMULATOR BEHAVIOUR" if observed and not error else "UNEXPECTED AUTOMATION ERROR"
    text = (f"Case {case_id or 'unknown'} | Trigger {field}={value} | "
            f"Scenario: {scenario.get('description', 'unknown')} | Expected stage: {expected_stage} | "
            f"Actual stage: {stage} | Observed error: {message} | "
            f"Expected behaviour: {expected} | {classification}")
    return {"case_id": case_id, "trigger": f"{field}={value}", "scenario": scenario.get("description", "unknown"),
            "expected_stage": expected_stage, "actual_stage": stage, "observed_error": message,
            "expected_behavior": expected, "classification": classification, "text": text}


def selected_cases(payloads, ref, case=None, category=None, all_cases=False):
    if case:
        if case not in payloads:
            raise ValueError(f"Unknown case: {case}")
        return [case]
    if category:
        matches = [cid for cid, scenario in ref.items()
                   if cid.startswith(category.upper()) or
                   scenario.get("category", "").casefold() == category.casefold()]
        if not matches:
            raise ValueError(f"Unknown category: {category}")
        return sorted(matches, key=lambda x: (x[0], int(x[1:])))
    if all_cases:
        return sorted(payloads, key=lambda x: (x[0], int(x[1:])))
    raise ValueError("Choose --case, --category, or --all.")


def make_row(case, payload, scenario, status, actual, blocker, duration=""):
    td = scenario.get("test_data", {})
    return {
        "case_id": case,
        "test_scenario": scenario.get("description", ""),
        "trigger_field": td.get("trigger_field", ""),
        "expected_outcome": scenario.get("expected_behavior", ""),
        "baseline_actual": "Not attempted; no baseline simulator evidence",
        "baseline_status": "UNVERIFIED",
        "final_actual": actual,
        "stage_reached": "Fixture validation only",
        "final_status": status,
        "duration_seconds": duration,
        "remaining_blocker": blocker,
        "scenario_context": "",
        "screenshot": "",
        "expected_provider_unavailability_status": "",
        "provider_recovery_status": "",
    }


BASIC_MESSAGES = {
    "A2": r"(?:unit|apartment).{0,55}(?:required|missing|must|enter)|(?:required|enter|provide).{0,55}(?:unit number|apartment number)",
    "A5": r"(?:p\.?\s*o\.?\s*box|post office box).{0,70}(?:not|cannot|invalid)|(?:cannot|not allowed|invalid).{0,70}p\.?\s*o\.?\s*box",
    "T7": r"(?:under maintenance|maintenance.{0,50}(?:unavailable|later|continue))",
}
PLAN_CASES = {"A4", "P2", "P11", "P13", "P14"}
LIVE_CASES = {"A1", "A3"} | set(BASIC_MESSAGES) | PLAN_CASES


CHECKOUT_MESSAGES = {
    "P3": r"phone.{0,70}(?:unavailable|not available)",
    "P4": r"(?:tv|video).{0,70}(?:unavailable|not available)",
    "P5": r"(?:leased )?gateway.{0,70}out of stock",
    "P9": r"broadband service fee.{0,40}\$10\.00\s*(?:/\s*mo|per month)",
    "C1": r"(?:already|existing).{0,70}(?:service|customer).{0,50}(?:this|current) address",
    "C2": r"(?:past.due|outstanding balance).{0,70}\$245\.67",
    "C4": r"name.{0,70}(?:does not|doesn't|doesn?t) match",
    "C5": r"(?:caller|you).{0,50}not.{0,30}account holder",
}
REVIEW_CASES = {"P1", "P6", "P7", "P8", "P12", "P15", "T1", "T2", "T5"}
INSTALL_CASES = {"I1", "I2", "I3", "P10"}
LIVE_CASES.update(set(CHECKOUT_MESSAGES) | REVIEW_CASES | INSTALL_CASES | {"C3", "T3", "T4", "T6"})


def visible_validation(scope, pattern):
    body = scope.locator("body")
    text = body.inner_text(timeout=10000)
    match = re.search(pattern, " ".join(text.split()), re.I)
    return (True, match[0]) if match else (False, "Required validation was absent from the visible checkout text.")


def inspect_review(page, row, order, automation):
    from decimal import Decimal
    case = row["case_id"]
    plan = order["Plan"]
    card = page.locator(".syncbdlmain:visible").filter(has=page.get_by_alt_text(str(order["Provider ID"]), exact=True)).filter(has=page.get_by_text(plan, exact=True))
    listing = card.inner_text(timeout=10000)
    listed = re.search(r"Base Price:\s*\$([0-9]+\.[0-9]{2})", listing, re.I)
    if case == "P12":
        card.get_by_role("button", name="View Details", exact=True).click()
        detail = page.locator("#product_basePriceInfo:visible").inner_text()
        terms = " ".join((listing + " " + detail).split())
        with_auto = re.search(r"Base Price:\s*\$(\d+\.99)\*", terms, re.I)
        without = re.search(r"\$(\d+\.\d{2})\s*(?:/mo\.?\s*)?without", terms, re.I)
        ok = with_auto and without and re.search(r"\*with autopay", terms, re.I) and Decimal(without[1])-Decimal(with_auto[1]) == 5
        return bool(ok), "Selected plan pricing: " + terms
    started = []
    automation.select_internet_offer(page, order, before_checkout=lambda: started.append(time.monotonic()))
    row["stage_reached"] = "Checkout review"
    checkout = page.frame_locator("#checkoutContent")
    body = checkout.locator("body")
    if case == "T2":
        retry = checkout.get_by_role("button", name=re.compile("^retry$", re.I))
        retry.wait_for(timeout=10000)
        retry.click()
    if case in {"T1", "T2"}:
        checkout.get_by_text("VIDEO", exact=True).first.wait_for(timeout=35000)
        elapsed = time.monotonic() - started[0]
        return case == "T2" or 25 <= elapsed <= 35, f"Checkout VIDEO options visible after {elapsed:.1f}s" + (" after Retry" if case == "T2" else "")
    if case == "T5":
        button = checkout.get_by_role("button", name="Continue >", exact=True)
        if button.count() != 1 or not button.is_visible():
            return False, "Expected Continue > navigation absent from checkout."
        return False, "Continue > visible; changes to account-holder field IDs and labels have not been verified."
    lines = [x.strip() for x in body.inner_text().splitlines() if x.strip()]
    if case in {"P1", "P6"}:
        pattern = re.compile(re.escape(plan) + r"\s*(?:base price|monthly price|price)?[:\s]*\$(\d+\.\d{2})", re.I)
        price = pattern.search(" ".join(lines))
        if not listed or not price:
            return False, "Could not identify both the selected plan list price and its checkout price."
        delta = Decimal(price[1]) - Decimal(listed[1])
        return delta == (5 if case == "P1" else -5), f"{plan}: list ${listed[1]}, checkout ${price[1]}, difference {delta}."
    if case == "P7":
        return visible_validation(checkout, r"(?:selected plan|plan).{0,45}(?:disappeared|removed|no longer available)")
    if case == "P8":
        checked = checkout.locator('select:visible option:checked, input[type="radio"]:visible:checked')
        choices = checked.evaluate_all("(els)=>els.map(e=>e.textContent || Array.from(e.labels || [], l => l.innerText).join(' '))")
        product = re.search(r"Product Name\s*:\s*([^\n]+)", "\n".join(lines), re.I)
        if product:
            choices.append(product[1])
        return "500" in plan and any(re.search(r"300\s*Mbps", x, re.I) for x in choices), f"Listed plan {plan}; selected controls {choices}"
    tables = checkout.locator("table:visible").filter(has_text=re.compile("monthly total", re.I))
    if tables.count() != 1:
        return False, "No unique monthly itemization table visible."
    items = tables.locator("tr").all_inner_texts()
    amounts = [(line, re.findall(r"\$(\d+\.\d{2})", line)) for line in items]
    totals = [Decimal(a[0]) for line,a in amounts if len(a)==1 and "monthly total" in line.lower()]
    charges = [Decimal(a[0]) for line,a in amounts if len(a)==1 and "total" not in line.lower()]
    return len(totals)==1 and bool(charges) and totals[0]-sum(charges)==5, f"Monthly itemization: {items}"


def inspect_checkout(page, row, order, automation):
    case = row["case_id"]
    row["stage_reached"] = "Selecting internet offer"
    if case in REVIEW_CASES:
        return inspect_review(page, row, order, automation)
    automation.select_internet_offer(page, order)
    checkout = page.frame_locator("#checkoutContent")
    checkout.locator("body").wait_for(state="visible")
    row["stage_reached"] = "Checkout review"
    if case in {"P3", "P4", "P9"}:
        matched, evidence = visible_validation(checkout, CHECKOUT_MESSAGES[case])
        if matched:
            return True, evidence
        lines = checkout.locator("body").inner_text().splitlines()
        key = {"P3": "phone|voice", "P4": "tv|video", "P9": "fee|10\\.00"}[case]
        relevant = [line.strip() for line in lines if re.search(key, line, re.I)]
        if case in {"P3", "P4"}:
            requested = "PHONE" if case == "P3" else "VIDEO"
            section = automation.product_section(checkout, requested)
            if section.count() == 1:
                visible = section.inner_text()
                if re.search(r"not (?:offered|available)|unavailable", visible, re.I):
                    return True, visible
                enabled = section.locator('input[type="radio"]:visible:enabled')
                options = enabled.evaluate_all("(els)=>els.map(e=>[e.value, ...Array.from(e.labels || [], l => l.innerText)].join(' '))")
                if len(options) == 1 and re.search(r"\bnone\b", options[0], re.I):
                    return True, f"{requested}: only enabled choice was {options[0]}"
                relevant.extend([visible, f"Enabled choices: {options}"])
        if case == "P9":
            fee = checkout.get_by_text("Broadband Service Fee", exact=True)
            if fee.count() == 1:
                fee_row = fee.locator("xpath=ancestor::tr[1]")
                if fee_row.count():
                    relevant.append(fee_row.inner_text())
        return False, "Observed checkout options: " + " | ".join(relevant)
    automation.customize_products(page, order)
    row["stage_reached"] = "Product Customization"
    if case == "T6":
        statement = checkout.get_by_text(re.compile(r"extra mandatory|additional mandatory", re.I)).filter(visible=True)
        if statement.count() != 1:
            return False, f"Extra mandatory statements visible: {statement.count()}"
        checks = statement.locator('xpath=ancestor::*[.//input[@type="checkbox"]][1]').get_by_role("checkbox", name=re.compile("read", re.I))
        return checks.count() == 1, f"{statement.inner_text()} (Read checkboxes: {checks.count()})"
    if case == "P5":
        return visible_validation(checkout, CHECKOUT_MESSAGES[case])
    automation.set_broadband_labels(page, requested=order.get("Broadband Labels Requested", False))
    automation.customize_equipment(page, order)
    row["stage_reached"] = "Account Holder Qualification"
    if case in INSTALL_CASES:
        automation.qualify_account_holder(page, order)
        row["stage_reached"] = "Installation and Payment"
        section = checkout.get_by_text(re.compile("^Select Installation Type")).locator('xpath=ancestor::*[.//input[@type="radio"]][1]')
        section.wait_for(state="visible", timeout=10000)
        choices = section.locator('input[type="radio"]:visible:enabled')
        labels = choices.evaluate_all("(els) => els.map(e => [e.value, ...Array.from(e.labels || [], l => l.innerText)].join(' '))")
        if case in {"I1", "I3"}:
            required = r"pro(?:fessional)?[ _-]*install" if case == "I1" else r"self[ _-]*install|standard[ _-]*shipping"
            return len(labels) == 1 and bool(re.search(required, labels[0], re.I)), f"Enabled installation options: {labels}"
        if case == "P10":
            text = " ".join(section.inner_text().split())
            match = re.search(r"professional install.{0,60}?\$150\.00", text, re.I)
            return bool(match), match[0] if match else "Observed installation choices: " + text
        for n, label in enumerate(labels):
            if re.search(r"pro(?:fessional)?[ _-]*install", label, re.I):
                choices.nth(n).check()
                break
        earliest = checkout.locator('input[type="date"]:visible').get_attribute("min", timeout=5000)
        today = page.evaluate("new Date().toLocaleDateString('en-CA')")
        from datetime import date
        delta = (date.fromisoformat(earliest) - date.fromisoformat(today)).days if earliest else None
        return delta == 21, f"Earliest selectable date {earliest}, browser date {today}, offset {delta} days."
    matched, evidence = visible_validation(checkout, CHECKOUT_MESSAGES[case])
    if matched:
        return matched, evidence
    if order.get("Account Holder Verified") is not True:
        raise PermissionError("Fixture lacks account-holder confirmation required by the existing workflow.")
    try:
        automation.qualify_account_holder(page, order)
    except Exception:
        matched, evidence = visible_validation(checkout, CHECKOUT_MESSAGES[case])
        if matched:
            return True, evidence
        raise
    return visible_validation(checkout, CHECKOUT_MESSAGES[case])


def inspect_checkpoint(page, row, order, automation):
    case = row["case_id"]
    dialogs = []
    def on_dialog(dialog):
        dialogs.append(dialog.message)
        dialog.dismiss()
    if case in BASIC_MESSAGES:
        page.on("dialog", on_dialog)
    automation.fill_basic_information(page, order, expect_advance=case not in BASIC_MESSAGES)
    if case in BASIC_MESSAGES:
        pattern = re.compile(BASIC_MESSAGES[case], re.I)
        for _ in range(25):
            lines = dialogs + page.locator("body").inner_text().splitlines()
            for line in lines:
                if pattern.search(line):
                    return True, line.strip()[:300]
            page.wait_for_timeout(200)
        return False, "No matching validation appeared after Forward."
    row["stage_reached"] = "Valid Address"
    if case == "A1":
        observed = automation.detect_a1_address_not_found(page)
        return observed, ("Address Not Matched and visible ZIP 99901 suggestion" if observed else "Missing validation or visible suggestion")
    automation.confirm_address(page)
    row["stage_reached"] = "Qualification"
    if case == "T3":
        expirations = []
        def handle_expiry(dialog):
            if re.search(r"session.{0,30}expired", dialog.message, re.I):
                expirations.append("Session expired")
                dialog.accept()
            else:
                dialog.dismiss()
        page.on("dialog", handle_expiry)
        automation.qualify_customer(page, order)
        return len(expirations) == 1, f"Recommendations reached, observed {len(expirations)} session expiry alerts."
    if case in {"C3", "T4"}:
        try:
            automation.qualify_customer(page, order)
        except Exception:
            if case == "C3":
                matched, evidence = visible_validation(page, r"(?:service|customer).{0,60}(?:another|different) address")
                if matched:
                    return True, evidence
            raise
        if case == "C3":
            return visible_validation(page, r"(?:service|customer).{0,60}(?:another|different) address")
        row["stage_reached"] = "Recommendations"
        popup = page.locator('[role="dialog"]:visible, dialog:visible, .modal:visible').filter(has_text=re.compile("promo", re.I))
        return popup.count() == 1, popup.first.inner_text()[:200] if popup.count() else "No visible promotion dialog."
    automation.qualify_customer(page, order)
    row["stage_reached"] = "Recommendations"
    if case == "A3":
        rows = page.locator("#rts_widget_content tr:visible").all_inner_texts()
        available = [r.split("\t")[0] for r in rows if r.split("\t")[-1].strip().lower() == "available"]
        row["final_actual"] = "Recommendations: " + " | ".join(rows)
        automation.open_internet_catalog(page)
        row["stage_reached"] = "Internet products"
        cards = page.locator(".syncbdlmain:visible").filter(has=page.locator(".productTitle:visible"))
        providers = cards.evaluate_all("(cards) => cards.map(c => [...c.querySelectorAll('img[alt]')].map(i => i.alt))")
        # The visible ProviderVZ product logo has numeric alt text in Concert.
        vz_only = bool(providers) and all(names == ["15506401"] for names in providers)
        recommendations_match = bool(available) and all(p.startswith("ProviderVZ") for p in available) and any(r.startswith("ProviderXX\tNot Available") for r in rows)
        detected = recommendations_match and vz_only
        row["expected_provider_unavailability_status"] = "PASS" if detected else "FAIL"
        row["provider_recovery_status"] = "not requested; checkpoint result preserved"
        row["final_actual"] = "Expected ProviderXX unavailability " + ("detected" if detected else "not detected") + ". " + row["final_actual"]
        return detected, row["final_actual"] + f"; Internet products: {len(providers)} cards, ProviderVZ only={vz_only}; logo IDs={providers}"

    automation.check_provider_availability(page, order)
    row["stage_reached"] = "Internet products"
    if case in CHECKOUT_MESSAGES or case in REVIEW_CASES or case in INSTALL_CASES or case == "T6":
        return inspect_checkout(page, row, order, automation)
    cards = page.locator(".syncbdlmain:visible").filter(has=page.get_by_alt_text(str(order["Provider ID"]), exact=True))
    titles = cards.locator(".productTitle:visible").all_inner_texts()
    details = cards.all_inner_texts()
    if not titles:
        return False, "No ProviderXX plan titles observed."
    if case == "A4":
        speeds = [re.search(r"(\d+)\s*Mbps", t, re.I) for t in titles]
        ok = all(speeds) and {m[1] for m in speeds} == {"300", "500"}
    elif case == "P2":
        ok = all("1-YEAR PRICING" not in t.upper() for t in titles)
    elif case == "P13":
        ok = any("gigabit connection" in t.lower() for t in titles) and not any(re.search(r"1\s+gig\b", t, re.I) for t in titles)
    elif case == "P14":
        ok = all("call for pricing" in d.lower() for d in details)
    else:
        gig = [d for d,t in zip(details,titles) if t.strip().lower() == "1 gig (1-year pricing)"]
        ok = len(gig) == 2 and any("$60.00" in d for d in gig) and any("$65.00" in d for d in gig)
    return bool(ok), "Provider plan cards: " + " | ".join(" ".join(d.split()) for d in details)


def observe_case(row, order, demo_password=None):
    started = time.monotonic()
    row["attempted_at"] = datetime.now(timezone.utc).isoformat()
    try:
        import run_from_api as workflow
        workflow.require_private_browser_logging()
        workflow.assert_non_sensitive_order(order, order.get("Customer ID"))
        row["stage_reached"] = "Launching Chromium"
        with workflow.sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            page = browser.new_page()
            setattr(page, "_test_case_id", row["case_id"])
            try:
                row["stage_reached"] = "Opening configured simulator"
                page.goto(workflow.automation.URL, wait_until="domcontentloaded", timeout=60000)
                row["stage_reached"] = "Waiting for authorized simulator session"
                if demo_password is not None:
                    from urllib.parse import urlsplit
                    expected = urlsplit(workflow.automation.URL)
                    current = urlsplit(page.url)
                    if (current.scheme, current.netloc) != ("https", expected.netloc):
                        raise RuntimeError("Simulator login origin mismatch.")
                    page.wait_for_selector('input[type="password"]:visible, button:has-text("START SESSION"):visible', timeout=15000)
                    password_field = page.locator('input[type="password"]:visible')
                    if password_field.count() == 1:
                        password_field.fill(demo_password)
                        page.get_by_role("button", name="Continue", exact=True).click()
                        password_field.wait_for(state="hidden", timeout=10000)
                workflow.wait_for_session(page, None)
                row["stage_reached"] = "Basic Information"
                matched, evidence = inspect_checkpoint(page, row, order, workflow.automation)
                row.update(final_status="PASS" if matched else "FAIL", final_actual=evidence, remaining_blocker="")
            finally:
                if row["final_status"] != "PASS" and row["stage_reached"] in (
                    "Basic Information", "Valid Address", "Qualification", "Recommendations", "Internet products",
                    "Selecting internet offer", "Checkout review", "Product Customization"
                ):
                    try:
                        row["screenshot"] = workflow.capture_case_error(page, row["case_id"])
                        for frame in page.frames if row["stage_reached"] in {"Valid Address", "Basic Information"} else []:
                            lines = frame.locator("body").inner_text(timeout=2000).splitlines()
                            for line in lines:
                                if re.search(r"match|suggest|invalid|not found|error|99901", line, re.I):
                                    print("Simulator:", line.strip()[:160], flush=True)
                    except Exception as capture_error:
                        print("Diagnostic capture:", type(capture_error).__name__, flush=True)
    except Exception as error:
        diagnostic = scenario_diagnostic(order, row["stage_reached"], error)
        row.update(final_status="BLOCKED" if isinstance(error, PermissionError) or type(error).__name__ == "ProviderCheckoutUnsupported" or row["stage_reached"] in {"Fixture validation only", "Launching Chromium", "Opening configured simulator", "Waiting for authorized simulator session"} else "FAIL", final_actual=f"Stopped at {row['stage_reached']}.",
                   remaining_blocker=diagnostic["text"])
    finally:
        if row["final_status"] != "PASS":
            print(scenario_diagnostic(order, row["stage_reached"], row["remaining_blocker"])["text"], flush=True)
        row["duration_seconds"] = round(time.monotonic() - started, 3)


def write_reports(rows, mode):
    REPORT_DIR.mkdir(exist_ok=True)
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "classification": {"PASS": 0, "FAIL": 0, "BLOCKED": 0, "UNVERIFIED": 0},
        "actual_simulator": {"attempted": False, "cases": []},
        "mock_based": {"attempted": False, "cases": []},
        "cases": rows,
    }
    attempts = [r["case_id"] for r in rows if r["stage_reached"] != "Fixture validation only"]
    report["actual_simulator"] = {"attempted": bool(attempts), "cases": attempts}
    for row in rows:
        status = row["final_status"]
        blocker = row["remaining_blocker"]
        if status == "PASS":
            row["result_type"] = "Expected simulator behavior observed"
        elif status == "FAIL":
            row["result_type"] = "Automation failure" if blocker else "Checkpoint assertion mismatch"
        elif status == "BLOCKED":
            row["result_type"] = "Execution prerequisite unavailable"
        else:
            row["result_type"] = "Unverified"
        row["failure_cause"] = (blocker or row["final_actual"]) if status in {"FAIL", "BLOCKED"} else ""
    for row in rows:
        report["classification"][row["final_status"]] += 1
    (REPORT_DIR / "final_results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    column_map = {
        "Case ID": "case_id", "Test Scenario": "test_scenario", "Trigger Field": "trigger_field",
        "Expected Outcome": "expected_outcome", "Baseline Actual": "baseline_actual",
        "Baseline Status": "baseline_status", "Final Actual": "final_actual",
        "Stage Reached": "stage_reached", "Final Status": "final_status",
        "Scenario context": "scenario_context", "Duration": "duration_seconds", "Remaining Blocker": "remaining_blocker",
    }
    column_map["Screenshot"] = "screenshot"
    column_map["Expected Provider Availability"] = "expected_provider_unavailability_status"
    column_map["Provider Recovery"] = "provider_recovery_status"
    column_map["Result type"] = "result_type"
    column_map["Failure cause"] = "failure_cause"
    columns = list(column_map)
    with (REPORT_DIR / "scenario_test_report.csv").open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows({label: row.get(key, "") for label, key in column_map.items()} for row in rows)
    summary = "\n".join(f"- {key}: {value}" for key, value in report["classification"].items())
    markdown = ["# Scenario test report", "", f"Generated: {report['generated_at']}", "",
                "## Final case status", "", summary, "", f"Simulator attempts: {len(attempts)}.",
                "## Cases", "",
                "| " + " | ".join(columns) + " |",
                "| " + " | ".join("---" for _ in columns) + " |"]
    for r in rows:
        vals = [r.get(key, "") for key in column_map.values()]
        markdown.append("| " + " | ".join(str(v).replace("|", "\\|").replace("\n", " ") for v in vals) + " |")
    md = "\n".join(markdown)
    (REPORT_DIR / "scenario_test_report.md").write_text(md, encoding="utf-8")
    html = "<!doctype html><meta charset='utf-8'><title>Scenario test report</title>" + \
        "<style>body{font:14px system-ui;margin:2rem}table{border-collapse:collapse}td,th{border:1px solid #bbb;padding:.35rem;text-align:left}th{background:#eee}</style>" + \
        f"<h1>Scenario test report</h1><p>Simulator attempts: {len(attempts)}</p><pre>" + \
        summary + "</pre><table><thead><tr>" + "".join(f"<th>{col}</th>" for col in columns) + "</tr></thead><tbody>" + \
        "".join("<tr>" + "".join(f"<td>{html_utils.escape(str(row.get(column_map[c], '')))}</td>" for c in columns) + "</tr>" for row in rows) + "</tbody></table>"
    (REPORT_DIR / "scenario_test_report.html").write_text(html, encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--case")
    group.add_argument("--category")
    group.add_argument("--all", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Validate and report selection only.")
    mode.add_argument("--execute", action="store_true", help="Run the selected simulator checkpoints.")
    parser.add_argument("--demo-login", action="store_true", help="Prompt once for the Concert demo password.")
    parser.add_argument("--fast", action="store_true", help="Use the workflow's fast synthetic form entry.")
    args = parser.parse_args(argv)
    demo_password = None
    if args.demo_login and args.execute:
        if not sys.stdin.isatty():
            parser.error("--demo-login requires an interactive terminal for hidden password entry.")
        import getpass
        demo_password = getpass.getpass("Concert demo password: ")
    started = time.monotonic()
    payloads, ref = load_and_validate()
    cases = selected_cases(payloads, ref, args.case.upper() if args.case else None,
                           args.category, args.all)
    if args.execute:
        status = "BLOCKED"
        actual = "No simulator checkpoint observed."
        blocker = "Existing runner requires interactive secure inputs and a manual-review browser/API session; no session was available to this invocation."
    else:
        status = "UNVERIFIED" if args.dry_run else "BLOCKED"
        actual = "Fixture and prerequisites validated; browser not opened." if args.dry_run else "Not executed; use --dry-run for non-invasive validation."
        blocker = "Dry run does not execute simulator." if args.dry_run else "Execution requires --execute and an available secure simulator adapter."
    duration = round(time.monotonic() - started, 3)
    rows = [
        make_row(
            cid, payloads[cid], ref[cid], status if cid in cases else "UNVERIFIED",
            actual if cid in cases else "Not selected in this invocation.",
            blocker if cid in cases else "No execution evidence for this case.",
            duration if cid in cases else "",
        )
        for cid in sorted(payloads, key=lambda x: (x[0], int(x[1:])))
    ]
    if args.execute:
        for row in rows:
            if row["case_id"] in cases:
                row.update(final_status="UNVERIFIED", final_actual="Awaiting execution.", remaining_blocker="")
        for row in rows:
            if row["case_id"] in LIVE_CASES and row["case_id"] in cases:
                print(f"Executing {row['case_id']}", flush=True)
                observe_case(row, payloads[row["case_id"]], demo_password)
                write_reports(rows, "execution-request")
            elif row["case_id"] in cases:
                row.update(final_status="BLOCKED", final_actual="Browser checkpoint was not executed.")
                row["remaining_blocker"] = "Secure operator input required." if ref[row["case_id"]]["execution"]["secure_input_required"] else "Submission checkpoint requires the authenticated API worker, secure runtime input and operator review." if row["case_id"].startswith("S") else "Live checkpoint assertion unavailable."
                print(f"{row['case_id']} BLOCKED at {row['stage_reached']}: {row['remaining_blocker']} No browser page to capture.", flush=True)
            if row["case_id"] in cases and row["final_status"] != "PASS":
                row["scenario_context"] = scenario_error_context(payloads[row["case_id"]], ref)
                print("Simulator scenario:", row["scenario_context"] or "No matching trigger", flush=True)
        status = ", ".join(sorted({r["final_status"] for r in rows if r["case_id"] in cases}))
    write_reports(rows, "dry-run" if args.dry_run else "execution-request")
    print(f"Validated {len(payloads)} payloads and {len(ref)} reference scenarios.")
    print(f"Selected {len(cases)} case(s); final status: {status}.")
    print(f"Reports written to {REPORT_DIR}.")
    if args.execute:
        return 0 if status == "PASS" else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
