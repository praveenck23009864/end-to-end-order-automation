from contextlib import suppress
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4
import random
import secrets
import os
import re
import time
import sys

from playwright.sync_api import expect, sync_playwright
import api_client
import new as automation
from sensitive_input import collect_sensitive_payload
from sensitive_data import (
    SensitiveDataError,
    assert_non_sensitive_order,
    get_api_token,
    require_private_browser_logging,
)
from jwe_crypto import encrypt_sensitive_payload, clear_sensitive_mapping
from collections.abc import Callable, Iterable
from typing import cast

Step = tuple[str, Callable[[], object]]

TIMEOUT_MS = getattr(automation, "TIMEOUT_MS", 30_000)
SLOW_MO_MS = getattr(automation, "SLOW_MO_MS", 50)
CONFIRMATION_SCREENSHOT_DIR = (
    Path(__file__).resolve().parent / "reports" / "screenshots"
)

MIN_DELAY_MS = 800
MAX_DELAY_MS = 2000


def _safe_exception_detail(error, sensitive=None, order=None):
    """Retain useful diagnostics while removing known customer/payment values."""
    detail = str(error) or type(error).__name__
    values = set()
    if isinstance(sensitive, dict):
        values.update(
            value for value in sensitive.values() if isinstance(value, str) and value
        )

    def collect_order_values(value):
        if isinstance(value, dict):
            for item in value.values():
                collect_order_values(item)
        elif isinstance(value, list):
            for item in value:
                collect_order_values(item)
        elif isinstance(value, str) and len(value) >= 3:
            values.add(value)

    collect_order_values(order)
    for value in sorted(values, key=len, reverse=True):
        detail = detail.replace(value, "[redacted]")
    detail = re.sub(r"(?<!\w)(?:\d[ -]?){9,19}(?!\w)", "[redacted-number]", detail)
    detail = re.sub(r"\b\d{3,4}\b", "[redacted-number]", detail)
    detail = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", "[redacted-date]", detail)
    detail = re.sub(r"\b[0-9a-fA-F]{64}\b", "[redacted-token]", detail)
    return detail[:1000]


def pause_for_review(message):
    """
    Wait for explicit Enter before allowing browser cleanup.
    Do not silently treat EOF as user confirmation.
    """
    while True:
        try:
            input(message)
            return True

        except EOFError:
            print(
                "\nERROR: Terminal input is unavailable. "
                "Chromium cannot be safely closed through this prompt.",
                flush=True,
            )
            raise RuntimeError(
                "Manual browser review could not be completed because "
                "terminal input is unavailable."
            )

        except KeyboardInterrupt:
            print(
                "\nBrowser review interrupted by the user.",
                flush=True,
            )
            raise


def forward_button(page):
    return page.get_by_role(
        "button",
        name=re.compile(r"^forward\s*>?$", re.I),
    ).filter(visible=True)


def check_automation_functions():
    required = (
        "validate_order",
        "fill_basic_information",
        "confirm_address",
        "qualify_customer",
        "check_provider_availability",
        "select_internet_offer",
        "customize_products",
        "set_broadband_labels",
        "customize_equipment",
        "qualify_account_holder",
        "complete_installation_and_payment",
    )

    missing = [
        name for name in required if not callable(getattr(automation, name, None))
    ]

    if missing:
        raise ValueError(
            "These functions are missing from new.py: " + ", ".join(missing)
        )


def extract_close_call(text, selected_plan):
    match = re.search(
        r"Today you ordered\s+(.+?)\s+and your order ID is\s+([A-Za-z0-9-]+)\b",
        text,
        re.I,
    )
    if not match:
        raise ValueError("Close Call confirmation or order ID is missing.")
    plan, order_id = match.group(1).strip(), match.group(2)
    if plan.casefold() != selected_plan.strip().casefold():
        raise ValueError("Close Call plan does not match the selected plan.")
    return order_id, plan


def read_authorization(page, order):
    """Check the mandatory statement for the current customer and provider."""

    customer_name = " ".join(
        part.strip()
        for part in (order.get("First Name", ""), order.get("Last Name", ""))
        if isinstance(part, str) and part.strip()
    )
    if not customer_name:
        raise RuntimeError("Authorization customer name is unavailable.")
    statement = (
        f"{customer_name}, do you authorize {order['Provider']} to process this order for the "
        "products and prices I have reviewed with you today, and agree to the "
        f"{order['Provider']} terms and conditions of service?"
    )
    normalized_statement = " ".join(statement.split())
    read_checkbox = None
    statement_frame = None
    statement_deadline = time.monotonic() + TIMEOUT_MS / 1000
    while time.monotonic() < statement_deadline and statement_frame is None:
        for frame in page.frames:
            try:
                visible_text = " ".join(frame.locator("body").inner_text().split())
                if normalized_statement.casefold() not in visible_text.casefold():
                    continue
                statement_frame = frame
                text_locator = frame.get_by_text(
                    re.compile(re.escape(normalized_statement), re.I)
                ).filter(visible=True)
                boxes = (
                    text_locator.locator(
                        'xpath=ancestor-or-self::*[.//input[@type="checkbox"]][1]'
                    )
                    .get_by_role("checkbox", name="Read", exact=True)
                    .filter(visible=True)
                )
                if boxes.count() == 1:
                    read_checkbox = boxes
                else:
                    direct = frame.get_by_role(
                        "checkbox", name="Read", exact=True
                    ).filter(visible=True)
                    if direct.count() == 1:
                        read_checkbox = direct
            except Exception:
                continue
            if statement_frame is not None:
                break
        if statement_frame is None:
            page.wait_for_timeout(100)

    if statement_frame is None:
        raise RuntimeError("Mandatory authorization statement was not found.")
    if read_checkbox is None:
        raise RuntimeError("Authorization Read checkbox was not uniquely associated.")

    # Check and verify.
    if not read_checkbox.is_checked():
        read_checkbox.check()

    if not read_checkbox.is_checked():
        raise RuntimeError("Authorization Read checkbox verification failed.")

    print("PASS: Authorization Read checkbox checked.", flush=True)


def complete_authorization(page, order, run_id=None):
    """Submit once after approval and verify checkout summary."""
    import os
    import database as db

    case_id = str(order.get("Test Case ID", "")).strip().upper()

    timeout_ms = max(TIMEOUT_MS, 120_000) if case_id == "S3" else TIMEOUT_MS

    read_authorization(page, order)

    submit_candidates = []

    for frame in page.frames:
        locator = frame.get_by_role(
            "button", name=re.compile(r"^\s*Submit Order\s*$", re.I)
        ).filter(visible=True)

        count = locator.count()

        if count:
            submit_candidates.append((locator, count))

    if sum(count for _, count in submit_candidates) != 1:
        raise RuntimeError("Submit Order button was not uniquely located.")

    submit_button = submit_candidates[0][0]

    if not submit_button.is_enabled():
        raise RuntimeError("Submit Order button is disabled.")

    print("PASS: Submit Order button located.", flush=True)

    submit_button.scroll_into_view_if_needed(timeout=TIMEOUT_MS)

    pause_for_review(
        "Review the authorization in Chromium, " "then press Enter to continue: "
    )

    if os.environ.get("ALLCONNECT_AUTHORIZED_DEMO") != "1":
        raise RuntimeError("Final submission requires explicitly authorized demo mode.")

    automation.validate_order(order)

    current_url = urlparse(page.url)
    configured_url = urlparse(automation.URL)

    if (current_url.scheme, current_url.netloc) != ("https", configured_url.netloc):
        raise RuntimeError(
            "Order submission is restricted to the configured simulator."
        )

    if run_id is None:
        raise RuntimeError("Order submission requires a tracked run.")

    db.claim_submission_action(run_id, "not_attempted", "attempting")

    checkpoint = "Submit Order click"

    try:
        print("ACTION: Clicking Submit Order.", flush=True)

        submit_button.click(timeout=timeout_ms)

        print("PASS: Submit Order click returned.", flush=True)

        checkpoint = "Order Summary validation"

        print(
            f"WAITING: Order Summary " f"(timeout: {timeout_ms / 1000:.0f} seconds).",
            flush=True,
        )

        wait_for_order_summary(page, order)

        print("PASS: Order Summary validated.", flush=True)

    except Exception as error:
        print(f"FAILED CHECKPOINT: {checkpoint}", flush=True)

        print(f"EXCEPTION TYPE: {type(error).__name__}", flush=True)

        db.set_submission_state(run_id, "ambiguous")

        raise RuntimeError(
            "Submission outcome is ambiguous; "
            "verify simulator status before retrying."
        ) from None

    print("PASS: CHECKOUT_COMPLETED", flush=True)


def selected_summary_checkbox(page, order):
    name = " ".join(
        str(order.get(k, "")).strip() for k in ("First Name", "Last Name")
    ).strip()
    values = [name, order.get("Provider"), order.get("Plan")]
    if not all(isinstance(v, str) and v.strip() for v in values):
        raise RuntimeError("Customer name, provider and selected plan are required.")
    matches = []
    for frame in page.frames:
        boxes = frame.get_by_role("checkbox").filter(visible=True)
        for index in range(boxes.count()):
            box = boxes.nth(index)
            if box.evaluate(
                """(el, values) => {
                for (let node = el.parentElement; node && node !== document.body; node = node.parentElement) {
                    if (node.querySelectorAll('input[type="checkbox"], [role="checkbox"]').length !== 1) break;
                    const text = (node.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    const contains = value => {
                        value = value.replace(/\\s+/g, ' ').trim().toLowerCase();
                        let pos = text.indexOf(value);
                        while (pos >= 0) {
                            if (!/[a-z0-9]/i.test(text[pos-1] || ' ') &&
                                !/[a-z0-9]/i.test(text[pos+value.length] || ' ')) return true;
                            pos = text.indexOf(value, pos+1);
                        }
                        return false;
                    };
                    if (values.every(contains) && /\\bCHECKOUT_COMPLETED\\b/i.test(text)) return true;
                }
                return false;
            }""",
                values,
            ):
                matches.append(box)
    if len(matches) != 1:
        raise RuntimeError(
            "Could not uniquely identify the customer's completed checkout row."
        )
    return matches[0]


def wait_for_order_summary(page, order):
    case_id = str(order.get("Test Case ID", "")).strip().upper()

    timeout_ms = max(TIMEOUT_MS, 120_000) if case_id == "S3" else TIMEOUT_MS

    deadline = time.monotonic() + timeout_ms / 1000
    last_error = None
    summary_detected = False

    while time.monotonic() < deadline:
        for frame in page.frames:
            heading = frame.get_by_text(
                re.compile(r"^\s*Order Summary\s*$", re.I)
            ).filter(visible=True)

            if heading.count():
                if not summary_detected:
                    print("PASS: Order Summary page detected.", flush=True)
                    summary_detected = True

                try:
                    checkbox = selected_summary_checkbox(page, order)

                    print("PASS: Matching checkout checkbox located.", flush=True)

                    return checkbox

                except RuntimeError as error:
                    if str(error) != last_error:
                        last_error = str(error)
                        print(f"ORDER SUMMARY VALIDATION: {last_error}", flush=True)

                break

        page.wait_for_timeout(250)

    raise TimeoutError(
        "Order Summary with matching CHECKOUT_COMPLETED " "row was not observed."
    )


def place_order_and_confirm(page, order, run_id):
    import database as db

    automation.validate_order(order)
    if os.environ.get("ALLCONNECT_AUTHORIZED_DEMO") != "1":
        raise RuntimeError("Final submission requires explicitly authorized demo mode.")
    current, configured = urlparse(page.url), urlparse(automation.URL)
    if (current.scheme, current.netloc) != ("https", configured.netloc):
        raise RuntimeError(
            "Order submission is restricted to the configured simulator."
        )
    run = db.get_run(run_id)
    if run["status"] != "running" or run["submission_state"] != "attempting":
        raise RuntimeError(
            "Placement requires this run's active checkout attempt; no retry is permitted."
        )
    try:
        checkbox = wait_for_order_summary(page, order)
        checkbox.check()

        if not checkbox.is_checked():
            raise RuntimeError("Selected plan checkbox was not checked.")

        print("PASS: Correct customer plan selected.", flush=True)
        buttons = [
            frame.get_by_role("button", name="Place Order", exact=True).filter(
                visible=True
            )
            for frame in page.frames
        ]
        if sum(button.count() for button in buttons) != 1:
            raise RuntimeError("Place Order button was not uniquely located.")
        button = next(button for button in buttons if button.count())
        if not button.is_enabled():
            raise RuntimeError("Place Order button is disabled.")
        checked_count = 0
        for frame in page.frames:
            boxes = frame.get_by_role("checkbox").filter(visible=True)
            checked_count += sum(
                boxes.nth(i).is_checked() for i in range(boxes.count())
            )
        if checked_count != 1:
            raise RuntimeError(
                "Unexpected additional checked orders; review the summary manually."
            )
        # Persist a one-way lease before the click; a second call must fail closed.
        db.claim_submission_action(run_id, "attempting", "placing")
        button.click()
        success = re.compile(
            r"Today you ordered\s+.+?\s+and your order ID is\s+\S+", re.I
        )
        deadline = time.monotonic() + TIMEOUT_MS / 1000
        confirmation = None
        confirmation_target = None
        while time.monotonic() < deadline:
            for frame in page.frames:
                matches = frame.get_by_text(success).filter(visible=True)
                if matches.count() == 1:
                    confirmation = matches.inner_text()
                    confirmation_target = matches
                    break
            if confirmation:
                break
            page.wait_for_timeout(100)
        if not confirmation:
            raise TimeoutError("Close Call confirmation was not observed.")
        if confirmation_target is None:
            raise RuntimeError("Confirmation screenshot target unavailable.")
        if not any(
            frame.get_by_text(re.compile(r"^\s*Close Call\s*$", re.I))
            .filter(visible=True)
            .count()
            for frame in page.frames
        ):
            raise RuntimeError("Close Call page was not identified.")
        provider_order_id, plan = extract_close_call(confirmation, order["Plan"])
        screenshot_dir = CONFIRMATION_SCREENSHOT_DIR
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        screenshot_path = screenshot_dir / f"close-call-{uuid4().hex}.png"
        # Capture only the confirmation message, excluding adjacent customer panels.
        masks = [
            frame.locator("input, textarea, [data-sensitive]") for frame in page.frames
        ]
        confirmation_target.screenshot(path=str(screenshot_path), mask=masks)
        if run_id is not None:
            db.save_order_confirmation(
                run_id, provider_order_id, plan, str(screenshot_path)
            )
    except Exception:
        if run_id is not None:
            try:
                db.set_submission_state(run_id, "ambiguous")
            except Exception:
                pass
        raise RuntimeError(
            "Submission outcome is ambiguous; verify simulator status before retrying."
        ) from None
    for message in (
        "Order placed successfully.",
        "Close Call page opened.",
        "Order ID retrieved.",
        "Screenshot saved.",
        "Database updated.",
    ):
        print(f"PASS: {message}", flush=True)
    print(
        f"ORDER COMPLETED SUCCESSFULLY\nPROVIDER ORDER ID: {provider_order_id}\nPlan: {plan}\nStatus: SUCCESS\nFinal Page: Close Call\nBrowser remains open.",
        flush=True,
    )
    print(
        f"Order ID: {provider_order_id} | Plan: {plan} | Screenshot: {screenshot_path} | Final status: confirmed",
        flush=True,
    )


def build_steps(
    page, order, sensitive=None, payment_required=None, run_id=None
) -> Iterable[Step]:
    existing_builder = getattr(automation, "build_steps", None)

    if callable(existing_builder):
        builder = cast(Callable[..., Iterable[Step]], existing_builder)
        steps = list(builder(page, order))
    else:
        steps: list[Step] = [
            (
                "filling Basic Information",
                lambda: automation.fill_basic_information(page, order),
            ),
            (
                "confirming matched address",
                lambda: automation.confirm_address(page),
            ),
            (
                "qualifying New / Transfer",
                lambda: automation.qualify_customer(page, order),
            ),
            (
                "checking provider availability",
                lambda: automation.check_provider_availability(page, order),
            ),
        ]

    open_plans = getattr(automation, "open_internet_plans", None)

    if callable(open_plans):
        open_plans_function = cast(Callable[..., object], open_plans)

        steps.append(
            (
                "opening internet plans",
                lambda: open_plans_function(page),
            )
        )

    steps.extend(
        [
            (
                "selecting internet offer",
                lambda: automation.select_internet_offer(page, order),
            ),
            (
                "selecting checkout products",
                lambda: automation.customize_products(page, order),
            ),
            (
                "setting Broadband Labels",
                lambda: automation.set_broadband_labels(
                    page,
                    requested=order.get(
                        "Broadband Labels Requested",
                        False,
                    ),
                ),
            ),
            (
                "selecting equipment",
                lambda: automation.customize_equipment(page, order),
            ),
            (
                "qualifying Account Holder",
                lambda: automation.qualify_account_holder(page, order),
            ),
        ]
    )
    if payment_required is None:
        payment_required = str(
            order.get("EZ Enroll", "")
        ).strip().lower() == "yes" or sample_payment_requested(order)
    steps.append(
        (
            "Step 3 installation and payment",
            lambda: automation.complete_installation_and_payment(
                page,
                order,
                sensitive,
                payment_required=payment_required,
            ),
        )
    )
    steps.append(
        ("Authorization and Submit Order", lambda: read_authorization(page, order))
    )
    steps.append(
        (
            "Submit Order",
            lambda: complete_authorization(page, order, run_id),
        )
    )

    steps.append(("Place Order", lambda: place_order_and_confirm(page, order, run_id)))
    return steps


def sample_payment_requested(order):
    return "--sample-payment" in sys.argv or order.get("Sample Payment") is True


def print_error_location(error):
    """Print source locations only, with no values, exception text or source lines."""
    current = error.__traceback__
    while current is not None:
        code = current.tb_frame.f_code
        basename = code.co_filename.replace("\\", "/").rsplit("/", 1)[-1]
        if basename in {
            "new.py",
            "run_from_api.py",
            "sensitive_data.py",
            "verify_payment_live.py",
            "inspect_payment_fields.py",
        }:
            print(f"ERROR LOCATION: {basename}:{current.tb_lineno} in {code.co_name}")
        current = current.tb_next


def record_failure(run_id, stage, error, page=None, order=None):
    cancelled = isinstance(error, KeyboardInterrupt)
    status = "cancelled" if cancelled else "failed"

    if cancelled:
        error_code = "interrupted"
    elif isinstance(error, api_client.ApiError):
        error_code = "api_unavailable"
    else:
        error_code = "automation_error"

    try:
        api_client.progress(
            run_id,
            status,
            stage,
            error_code,
        )
    except api_client.ApiError:
        print(
            "Could not save the final status. " f"Check /runs/{run_id} before retrying."
        )

    print(f"{status.upper()} during {stage}.")
    print(f"Error type: {type(error).__name__}")
    print(f"Run ID: {run_id}")

    if order is not None:
        try:
            from run_json_scenarios import scenario_diagnostic

            print(scenario_diagnostic(order, stage, error)["text"], flush=True)
        except (OSError, ValueError, KeyError):
            print("Scenario diagnostic reference unavailable.", flush=True)

    if isinstance(error, SensitiveDataError):
        # Messages from this controlled exception contain no customer values.
        print(f"DETAIL: {error}", flush=True)
    elif isinstance(error, ValueError):
        # Only expose known static validation messages. Other ValueErrors may
        # contain values copied from an order or form.
        safe_messages = {
            "No automation steps were configured.",
            "Use a predefined workflow stage without customer values.",
            "Invalid run status.",
            "Invalid error code.",
            "Invalid submission state.",
            "Submission state cannot be changed from its current state.",
            "A finished run cannot be changed or restarted.",
        }
        if str(error) in safe_messages:
            print(f"DETAIL: {error}", flush=True)

    print_error_location(error)

    if page is not None:
        with suppress(Exception):
            if not page.is_closed():
                pause_for_review(
                    "Inspect the browser. " "Press Enter to close Chromium: "
                )

    raise SystemExit(130 if cancelled else 1) from None


def _visible_action_candidates(page, pattern, *, prefer_role=True):
    """Find visible controls matching a label across the main page and frames."""
    candidates = []
    for frame in page.frames:
        try:
            if prefer_role:
                locator = frame.get_by_role("button", name=pattern).filter(visible=True)
                count = locator.count()
                if count:
                    candidates.append((frame, locator, count))
                    continue
            locator = frame.get_by_text(pattern).filter(visible=True)
            count = locator.count()
            if count:
                candidates.append((frame, locator, count))
        except Exception:
            continue
    return candidates


def _wait_for_unique_action(page, pattern, description, *, timeout_ms=600_000):
    """Wait for one visible action across frames; fail closed on ambiguity."""
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        candidates = _visible_action_candidates(page, pattern)
        total = sum(count for _, _, count in candidates)
        if total == 1:
            frame, locator, _ = candidates[0]
            if not locator.is_enabled():
                page.wait_for_timeout(200)
                continue
            return frame, locator
        if total > 1:
            raise RuntimeError(
                f"{description} was ambiguous: found {total} visible matches. "
                "No navigation click was performed."
            )
        if page.is_closed():
            raise RuntimeError("Browser page closed during session setup.")
        page.wait_for_timeout(250)
    raise TimeoutError(
        f"Timed out waiting for {description}. Confirm manual login and inspect the simulator."
    )


def _visible_text_exists(page, pattern):
    for frame in page.frames:
        try:
            if frame.get_by_text(pattern).filter(visible=True).count():
                return True
        except Exception:
            continue
    return False


def detect_simulator_errors(page, order, stage):
    """Read visible simulator alerts and validation errors across all frames."""
    selectors = (
        '[role="alert"]',
        '[role="dialog"]',
        '[aria-live="assertive"]',
        '[aria-invalid="true"]',
        ":invalid",
        '[class*="error" i]:visible',
        '[class*="warning" i]:visible',
        '[class*="alert" i]:visible',
        '[class*="validation" i]:visible',
        '[data-testid*="error" i]:visible',
        '[data-testid*="warning" i]:visible',
    )
    attempt = getattr(page, "_simulator_action_attempt", 0)
    seen = getattr(page, "_simulator_reported", set())
    found = list(getattr(page, "_simulator_dialog_messages", []))
    page._simulator_dialog_messages = []
    for frame in page.frames:
        try:
            for modal in frame.locator(
                '.notice-overlay:visible .notice[role="alertdialog"]:visible'
            ).all():
                text = " ".join(
                    (
                        modal.locator("p").inner_text(timeout=500)
                        or modal.inner_text(timeout=500)
                    ).split()
                )
                if text and text not in found:
                    found.append(text)
                    screenshot = capture_case_error(
                        page, str(order.get("Test Case ID", "simulator"))
                    )
                    page._simulator_screenshot = screenshot
                    page._simulator_popup = True
        except Exception:
            pass
        for selector in selectors:
            try:
                for item in frame.locator(selector).all():
                    if item.is_visible():
                        text = " ".join((item.inner_text(timeout=500) or "").split())
                        if not text:
                            text = (
                                item.get_attribute("validationMessage") or ""
                            ).strip()
                        if text and text not in found:
                            found.append(text)
            except Exception:
                continue
        try:
            modal_texts = frame.locator("body *").evaluate_all(
                "els => els.filter(e => { const s=getComputedStyle(e), r=e.getBoundingClientRect(), t=e.innerText?.trim()||'', tag=e.tagName; const excluded=e.closest('nav,header,aside,footer,[role=navigation],[role=menu],[role=menubar],[role=toolbar],.navbar,.sidebar,.links-center'); return !excluded && !['NAV','HEADER','ASIDE','FOOTER'].includes(tag) && r.width>0 && r.height>0 && s.visibility==='visible' && s.display!=='none' && (tag==='DIALOG' || e.getAttribute('aria-modal')==='true' || (s.position==='fixed' && (parseInt(s.zIndex)||0)>=1000 && t.length>0 && t.length<2000)) && t && ![...e.children].some(c => c.innerText?.trim()===t); }).map(e => e.innerText.trim())"
            )
            for text in modal_texts:
                text = " ".join(text.split())
                if text and text not in found:
                    found.append(text)
                    page._simulator_popup = True
        except Exception:
            pass
    if not found:
        return []
    unique = []
    for message in found:
        key = (stage, attempt, " ".join(message.split()))
        if key not in seen:
            seen.add(key)
            unique.append(message)
    page._simulator_reported = seen
    found = unique
    if not found:
        return []
    import run_json_scenarios as scenarios

    refs = {
        s["test_case_id"]: s
        for s in scenarios._read_json(scenarios.REFERENCE_PATH)["scenarios"]
    }
    case = str(order.get("Test Case ID", "")).upper()
    scenario = refs.get(case, {})
    expected_stage = scenario.get("checkpoint", "")
    expected = scenario.get("expected_behavior", "")
    combined = " ".join(found).casefold()
    temporary = any(
        word in combined
        for word in (
            "temporarily unavailable",
            "service is unavailable",
            "try again",
            "maintenance",
        )
    )
    informational = any(
        word in combined for word in ("successfully", "information", "please note")
    )
    blocking = (
        not temporary
        and not informational
        and any(
            word in combined
            for word in (
                "declined",
                "not qualify",
                "not found",
                "unavailable",
                "past due",
                "invalid",
                "failed",
                "required",
                "unable",
                "expired",
                "could not verify",
                "couldn't verify",
                "cannot be verified",
                "identity verification",
            )
        )
    )
    if blocking and not getattr(page, "_simulator_screenshot", None):
        page._simulator_screenshot = capture_case_error(page, case or "unknown")
    secure = bool(scenario.get("execution", {}).get("secure_input_required"))
    safe = []
    for message in found:
        message = re.sub(r"\b\d{3}-?\d{2}-?\d{4}\b", "[masked]", message)
        message = re.sub(r"\b(?:\d[ -]*?){13,19}\b", "[masked payment]", message)
        for key in (
            "First Name",
            "Last Name",
            "Address 1",
            "Address 2",
            "City",
            "Zip",
            "Call ID",
        ):
            value = str(order.get(key, "")).strip()
            if value and len(value) > 2:
                message = re.sub(
                    re.escape(value), "[masked customer data]", message, flags=re.I
                )
        message = re.sub(
            r"(?i)(ssn|social security number|dob|date of birth)(\s*(?:is|:|=)?\s*)[\w/-]+",
            r"\1\2[masked secure input]",
            message,
        )
        safe.append(message)
    is_popup = getattr(page, "_simulator_popup", False)
    print(
        "SIMULATOR POPUP DETECTED" if is_popup else "SIMULATOR ERROR DETECTED",
        flush=True,
    )
    page._simulator_popup = False
    print(
        f"Test Case: {case or 'unknown'}\nStage: {stage}\nAttempt: {getattr(page, '_credit_attempt', 1)}\nClassification: {'TEMPORARY SERVICE ERROR' if temporary else 'INFORMATIONAL' if informational else 'BLOCKING ERROR' if blocking else 'WARNING'}",
        flush=True,
    )
    for message in safe:
        print(message, flush=True)
    if is_popup or blocking:
        print(
            f"Screenshot: {getattr(page, '_simulator_screenshot', None) or '[capture failed; see screenshot diagnostic]'}",
            flush=True,
        )
    print(
        f"Expected stage: {expected_stage}\nExpected behaviour: {expected}", flush=True
    )
    scenario_stage_match = bool(expected_stage) and any(
        part.casefold() in stage.casefold()
        for part in re.split(r"[/→,]", expected_stage)
    )
    expected_match = any(
        token in combined
        for token in re.findall(r"[a-z]{5,}", str(expected).casefold())[:5]
    )
    if scenario_stage_match and expected and not expected_match:
        print(
            "Scenario mismatch: actual simulator message does not match the expected scenario behaviour.",
            flush=True,
        )
    if getattr(page, "_run_id", None):
        from run_events import hub

        screenshot_value = getattr(page, "_simulator_screenshot", None)
        screenshot_ref = (
            Path(screenshot_value).name
            if isinstance(screenshot_value, (str, Path)) and screenshot_value
            else None
        )
        if screenshot_ref:
            hub.register_screenshot(page._run_id, screenshot_ref)
        hub.publish(
            page._run_id,
            {
                "type": "simulator_error",
                "case_id": case,
                "stage": stage,
                "message": " | ".join(safe),
                "classification": "blocking" if blocking else "warning",
                "screenshot_ref": screenshot_ref,
            },
        )
    if temporary and case == "K5" and re.search(r"credit", stage, re.I):
        print("Action: Controlled retry, if permitted.", flush=True)
        page._simulator_retry_allowed = True
        return safe
    if blocking:
        raise automation.BrowserWorkflowError(
            "Simulator reported a blocking condition: " + " | ".join(safe)
        )
    return safe


def register_simulator_dialog_handler(page):
    """Capture native JavaScript dialogs before accepting or dismissing them."""
    if getattr(page, "_simulator_dialog_handler_registered", False):
        return
    page._simulator_dialog_messages = []

    def capture(dialog):
        page._simulator_dialog_messages.append(dialog.message)
        page._simulator_popup = True
        print(f"SIMULATOR POPUP DETECTED\n{dialog.message}", flush=True)
        dialog.accept() if dialog.type == "alert" else dialog.dismiss()

    page.on("dialog", capture)
    page._simulator_dialog_handler_registered = True


def wait_for_session(page, run_id):
    """After manual login, start the simulator session and advance Greetings."""
    del run_id  # The session wait does not update run progress.
    if page.is_closed():
        raise RuntimeError("Browser page closed during session setup.")

    print(
        "Complete the simulator login manually in Chromium. "
        "Automation will click START SESSION and Forward > when those screens appear.",
        flush=True,
    )

    start_pattern = re.compile(r"^\s*START\s+SESSION\s*$", re.I)
    greetings_pattern = re.compile(r"^\s*Greetings\s*$", re.I)
    forward_pattern = re.compile(r"^\s*Forward\s*>\s*$", re.I)

    # If the operator has already clicked START SESSION, do not click it again.
    if not _visible_text_exists(page, greetings_pattern):
        _, start_button = _wait_for_unique_action(
            page, start_pattern, "START SESSION button"
        )
        start_button.click(timeout=TIMEOUT_MS)
        print("PASS: START SESSION clicked.", flush=True)

    # The Greetings screen must be visible before its Forward action is used.
    deadline = time.monotonic() + TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        if _visible_text_exists(page, greetings_pattern):
            break
        if page.is_closed():
            raise RuntimeError(
                "Browser page closed before the Greetings screen loaded."
            )
        page.wait_for_timeout(200)
    else:
        raise TimeoutError("Greetings screen did not appear after START SESSION.")

    _, forward = _wait_for_unique_action(
        page, forward_pattern, "Greetings Forward > button", timeout_ms=TIMEOUT_MS
    )
    forward.click(timeout=TIMEOUT_MS)
    print("PASS: Greetings Forward > clicked.", flush=True)

    # Confirm that navigation reached Basic Information before running the
    # existing fill_basic_information() step. Do not click Forward a second time.
    deadline = time.monotonic() + TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        for frame in page.frames:
            try:
                if frame.locator("#ssZipCode:visible").count() == 1:
                    print("PASS: Basic Information screen is ready.", flush=True)
                    return
            except Exception:
                continue
        if page.is_closed():
            raise RuntimeError("Browser page closed before Basic Information loaded.")
        page.wait_for_timeout(200)
    raise TimeoutError(
        "Basic Information screen was not detected after Greetings Forward. "
        "The existing form automation was not started."
    )


def capture_case_error(page, case_id):
    """Capture a pre-sensitive simulator checkpoint before the browser closes."""
    if not re.fullmatch(r"[APICKTS][0-9]{1,2}", str(case_id)):
        return None
    try:
        path = (
            Path(__file__).resolve().parent
            / "reports"
            / f"{case_id}-error-{time.time_ns()}.png"
        )
        path.parent.mkdir(exist_ok=True)
        page.screenshot(
            path=str(path),
            timeout=5000,
            mask=[
                frame.locator("input, textarea, [contenteditable=true]")
                for frame in page.frames
            ],
        )
        print(f"Screenshot: {path}", flush=True)
        return str(path)
    except Exception as error:
        print(f"Screenshot unavailable: {type(error).__name__}", flush=True)
        return None


def run_backend_workflow(run_id, order, sensitive, payment_required):
    """Run Playwright in the authenticated API process with decrypted RAM data."""
    import database as db

    stage = "validating saved order"
    browser = None
    playwright = None
    page = None
    try:
        assert_non_sensitive_order(order, order.get("Customer ID"))
        automation.validate_order(order)
        playwright = sync_playwright().start()
        try:
            stage = "opening simulator"
            db.update_run(run_id, "running", stage)
            browser = playwright.chromium.launch(
                headless=False,
                slow_mo=0 if "--fast" in sys.argv else SLOW_MO_MS,
            )
            page = browser.new_page(viewport={"width": 1600, "height": 1000})
            setattr(page, "_run_id", run_id)
            page.set_default_timeout(TIMEOUT_MS)
            register_simulator_dialog_handler(page)
            expect.set_options(timeout=TIMEOUT_MS)
            page.goto(automation.URL, wait_until="domcontentloaded", timeout=60_000)

            stage = "waiting for login / session screen"
            wait_for_session(page, run_id)
            stage = "preparing automation steps"
            steps = list(build_steps(page, order, sensitive, payment_required, run_id))
            if not steps:
                raise ValueError("No automation steps were configured.")
            for index, (stage, action) in enumerate(steps, start=1):
                db.update_run(run_id, "running", stage)
                from run_events import hub

                hub.publish(
                    run_id,
                    {
                        "type": "progress",
                        "status": "running",
                        "stage": stage,
                        "step": index,
                        "total_steps": len(steps),
                    },
                )
                print(f"STEP {index}/{len(steps)}: {stage}", flush=True)
                action()
                detect_simulator_errors(page, order, stage)
            db.update_run(run_id, "installation_completed", "order submitted")
            from run_events import hub

            confirmation = db.get_order_confirmation(run_id)
            hub.publish(
                run_id,
                {
                    "type": "status",
                    "status": "installation_completed",
                    "stage": "order submitted",
                },
            )
            if confirmation:
                hub.publish(
                    run_id,
                    {
                        "type": "order_confirmed",
                        "provider_order_id": confirmation["provider_order_id"],
                    },
                )

            print(
                "\nAutomation completed successfully.",
                "\nClose Call page is open for manual review.",
                "\nPress Enter in this API terminal when you want to close Chromium.",
                flush=True,
            )

            pause_for_review("Press Enter to close the browser: ")

            # The finally block owns browser/manager cleanup on both paths.
        except BaseException:
            # The outer handler must inspect/hold the live browser before the
            # Playwright driver is stopped.
            raise

    except BaseException as error:
        if page is not None:
            try:
                detect_simulator_errors(page, order, stage)
            except automation.BrowserWorkflowError:
                pass
            except Exception:
                pass
        cancelled = isinstance(error, (KeyboardInterrupt, SystemExit))
        status = "cancelled" if cancelled else "failed"
        failure_code = (
            "interrupted"
            if cancelled
            else (
                "api_unavailable"
                if isinstance(error, api_client.ApiError)
                else "automation_error"
            )
        )
        try:
            current = db.get_run(run_id)
            submission_state = current.get("submission_state", "not_attempted")
            if submission_state in ("attempting", "placing", "ambiguous", "unknown"):
                if submission_state in ("attempting", "placing"):
                    db.set_submission_state(run_id, "ambiguous")
                db.update_run(
                    run_id, "running", "submission outcome ambiguous", "manual_recovery"
                )
                status = "manual verification required"
            elif submission_state == "confirmed":
                db.update_run(
                    run_id,
                    "installation_completed",
                    "order submitted",
                    "manual_recovery",
                )
                status = "submitted"
            else:
                db.update_run(run_id, status, stage, failure_code)
            from run_events import hub

            hub.publish(
                run_id,
                {
                    "type": "status",
                    "status": status,
                    "stage": stage,
                    "error_code": failure_code,
                },
            )
        except Exception as persist_error:
            print(
                f"WORKFLOW ERROR run_id={run_id} type={type(error).__name__} "
                f"detail={_safe_exception_detail(error, sensitive, order)}; "
                f"STATUS WRITE ERROR type={type(persist_error).__name__} "
                f"detail={_safe_exception_detail(persist_error, sensitive, order)}. "
                f"Inspect GET /runs/{run_id} before retrying.",
                flush=True,
            )

        print(
            f"{status.upper()} function=run_backend_workflow "
            f"stage={stage} exception={type(error).__name__} "
            f"detail={_safe_exception_detail(error, sensitive, order)}.",
            flush=True,
        )

        case_id = order.get("Test Case ID", "")
        if re.fullmatch(r"[APICKTS][0-9]{1,2}", str(case_id)):
            print(f"Case: {case_id}", flush=True)
            try:
                from run_json_scenarios import scenario_diagnostic

                print(scenario_diagnostic(order, stage, error)["text"], flush=True)
            except (OSError, ValueError, KeyError):
                print("Simulator scenario reference unavailable.", flush=True)
            if page is not None and stage in {
                "filling Basic Information",
                "confirming matched address",
                "qualifying New / Transfer",
                "checking provider availability",
                "opening internet plans",
                "selecting internet offer",
                "selecting checkout products",
                "setting Broadband Labels",
                "selecting equipment",
            }:
                capture_case_error(page, case_id)
            else:
                print("Screenshot unavailable at this checkpoint.", flush=True)

        # Print source locations without exposing sensitive values.
        print_error_location(error)

        if isinstance(
            error,
            (SensitiveDataError, automation.BrowserWorkflowError, api_client.ApiError),
        ):
            print(
                f"SAFE DETAIL: {_safe_exception_detail(error, sensitive, order)}",
                flush=True,
            )
        elif isinstance(error, ValueError):
            safe_messages = {
                "No automation steps were configured.",
                "Use a predefined workflow stage without customer values.",
                "Invalid run status.",
                "Invalid error code.",
                "Invalid submission state.",
                "Submission state cannot be changed from its current state.",
                "A finished run cannot be changed or restarted.",
            }
            if str(error) in safe_messages:
                print(
                    f"SAFE DETAIL: {_safe_exception_detail(error, sensitive, order)}",
                    flush=True,
                )

        # Keep Chromium open for inspection after a failure.
        if browser is not None:
            try:
                if browser.is_connected():
                    print(
                        "Browser remains open. Inspect the failed page.",
                        flush=True,
                    )
                    pause_for_review("Press Enter in this terminal to close Chromium: ")
            except Exception:
                print("Could not keep the browser open for inspection.", flush=True)

            if isinstance(error, (SensitiveDataError, automation.BrowserWorkflowError)):
                print(
                    f"SAFE DETAIL: {_safe_exception_detail(error, sensitive, order)}",
                    flush=True,
                )
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception as close_error:
                print(
                    f"BROWSER CLEANUP ERROR run_id={run_id} "
                    f"type={type(close_error).__name__} "
                    f"detail={_safe_exception_detail(close_error, sensitive, order)}",
                    flush=True,
                )
            browser = None
        if playwright is not None:
            try:
                playwright.stop()
            except Exception as stop_error:
                print(
                    f"PLAYWRIGHT CLEANUP ERROR run_id={run_id} "
                    f"type={type(stop_error).__name__}",
                    flush=True,
                )
            playwright = None
        try:
            clear_sensitive_mapping(sensitive)
        except Exception as clear_error:
            print(
                f"SENSITIVE MEMORY CLEANUP ERROR run_id={run_id} "
                f"type={type(clear_error).__name__}",
                flush=True,
            )


def main():
    """Collect and encrypt sensitive values, then submit JWE to the API worker."""
    print("AUTOMATION FILE:", automation.__file__)
    payload = None
    compact_jwe = None
    try:
        check_automation_functions()
        require_private_browser_logging()
        get_api_token()
        test_case_id, choice = select_test_case(load_test_case_choices())
        print(f"Selected Test Case ID: {test_case_id}")
        print(f"Database Order ID: {choice}")
        order = api_client.load_order(choice)
        assert_non_sensitive_order(order, choice)
        automation.validate_order(order)

        active_runs = api_client.list_runs(order_id=choice, status="running")
        if active_runs:
            active = active_runs[0]
            print(
                f"An active run already exists for Database Order ID {choice} "
                f"(Test Case ID {test_case_id}):"
            )
            print(f"Run ID: {active.get('id', 'unknown')}")
            print(f"Status: {active.get('status', 'unknown')}")
            print(f"Stage: {active.get('stage', 'unknown')}")
            print("Stopping without collecting sensitive information.")
            raise SystemExit(1)

        choice, order = create_fresh_test_order(choice, order, test_case_id)
        print(f"Fresh Database Order ID: {choice}")
        ez_enroll = str(order.get("EZ Enroll", "")).strip().lower()

        if ez_enroll not in {"yes", "no"}:
            raise ValueError("EZ Enroll must be Yes or No.")

        payment_required = ez_enroll == "yes"
        run_id = str(uuid4())
        # The API remains the final authority on duplicate and completed runs.
        # Collection begins only after this insert succeeds.
        api_client.begin_run(choice, run_id)

        try:
            key_document = api_client.get_sensitive_public_key()
            payload = collect_sensitive_payload(payment_required=payment_required)
            compact_jwe = encrypt_sensitive_payload(
                payload,
                order_id=choice,
                run_id=run_id,
                payment_required=payment_required,
                public_document=key_document,
            )
        except (KeyboardInterrupt, EOFError) as error:
            _finish_input_run(run_id, cancelled=True)
            raise SystemExit(
                "Sensitive input cancelled; the new run was closed safely."
            ) from None
        except Exception as error:
            _finish_input_run(run_id, cancelled=False)
            if isinstance(error, SensitiveDataError):
                detail = f" {error}"
            else:
                detail = f" ({type(error).__name__})"
            raise SystemExit(
                f"Sensitive input failed; the new run was closed safely.{detail}"
            ) from None

        api_client.submit_sensitive_payload(run_id, compact_jwe)
        print(
            f"Run {run_id} accepted by the API worker. Sensitive values were not logged."
        )

        print(
            "The browser is controlled by the API process; complete login there for manual review."
        )
    except (
        api_client.ApiError,
        FileNotFoundError,
        ValueError,
        AttributeError,
        KeyboardInterrupt,
        EOFError,
    ) as error:
        order_for_diagnostic = locals().get("order")
        if order_for_diagnostic is not None:
            try:
                from run_json_scenarios import scenario_diagnostic

                print(
                    scenario_diagnostic(order_for_diagnostic, "CLI preflight", error)[
                        "text"
                    ],
                    flush=True,
                )
            except (OSError, ValueError, KeyError):
                print("Scenario diagnostic reference unavailable.", flush=True)
        raise SystemExit(str(error) or "Cancelled.") from None
    finally:
        if "payload" in locals():
            clear_sensitive_mapping(payload)
        if "compact_jwe" in locals():
            compact_jwe = None


def _finish_input_run(run_id, *, cancelled):
    """Close only the run created by this invocation after collection fails."""
    status = "cancelled" if cancelled else "failed"
    error_code = "interrupted" if cancelled else "startup_error"
    try:
        api_client.progress(run_id, status, "manual recovery", error_code)
    except api_client.ApiError:
        print(
            f"Could not close run {run_id}. Inspect GET /runs/{run_id} before retrying."
        )


TEST_CASE_CATEGORY_ORDER = ("M", "A", "P", "I", "C", "K", "T", "S")


def create_fresh_test_order(source_id, order, test_case_id, *, reader=None):
    if reader is None:
        reader = input
    if os.environ.get("ALLCONNECT_AUTHORIZED_DEMO") != "1":
        raise ValueError("Fresh orders require ALLCONNECT_AUTHORIZED_DEMO=1.")
    if (
        automation.URL
        != "https://lemon-forest-0915c3c1e.6.azurestaticapps.net/allconnect/"
    ):
        raise ValueError("Fresh orders are restricted to the authorized simulator.")
    related = set()
    for key in api_client.list_order_ids():
        item = api_client.load_order(key)
        if item.get("Test Case ID", "").upper() == test_case_id.upper():
            related.add(str(key))
    verified = {}
    for run in api_client.list_runs():
        if str(run.get("order_id")) not in related:
            continue
        if run.get("status") == "running":
            raise ValueError("A test case run is active; resolve it before retesting.")
        state = run.get("submission_state")
        unresolved = state not in ("not_attempted", "not_submitted", "confirmed") or (
            run.get("status") == "installation_completed"
            and state == "not_attempted"
            and not run.get("final_order_submitted")
        )
        if unresolved:
            run_id = run["id"]
            print(
                f"Verify simulator outcome for run {run_id}, order {run['order_id']}."
            )
            outcome = reader(
                "After checking the simulator, type submitted or not_submitted (blank cancels): "
            ).strip()
            if outcome not in ("submitted", "not_submitted"):
                raise ValueError(
                    "Simulator outcome was not verified; retest cancelled."
                )
            verified[run_id] = outcome
    key = "demo_" + str(uuid4()).replace("-", "")
    existing_calls = {
        str(api_client.load_order(k).get("Call ID", ""))
        for k in api_client.list_order_ids()
    }
    while True:
        call_id = f"{secrets.randbelow(10**10):010d}"
        if call_id not in existing_calls:
            break
    fresh = dict(order, **{"Customer ID": key, "Call ID": call_id})
    api_client.create_demo_order(key, fresh, str(source_id), verified)
    return key, fresh


def load_test_case_choices():
    """Read Test Case IDs from every order payload through the authenticated API."""
    choices = []
    for order_id in api_client.list_order_ids():
        if not str(order_id).isdigit() or not 1 <= int(order_id) <= 66:
            continue
        order = api_client.load_order(order_id)
        test_case_id = order.get("Test Case ID")
        if isinstance(test_case_id, str) and test_case_id.strip():
            choices.append((test_case_id.strip().upper(), str(order_id)))

    by_case = {}
    for test_case_id, order_id in choices:
        normalized = test_case_id.casefold()
        if normalized in by_case:
            raise ValueError(
                f"Duplicate Test Case ID {test_case_id} exists in the orders table. "
                "Resolve the duplicate before running a scenario."
            )
        by_case[normalized] = (test_case_id, order_id)
    return list(by_case.values())


def select_test_case(choices, *, reader=None, output=None):
    """Display scenarios by category and resolve a case-insensitive exact ID."""
    if reader is None:
        reader = input
    if output is None:
        output = print
    if not choices:
        raise ValueError(
            "No orders with a Test Case ID were found in the orders table."
        )

    category_rank = {
        category: index for index, category in enumerate(TEST_CASE_CATEGORY_ORDER)
    }
    ordered = sorted(
        choices,
        key=lambda item: (
            category_rank.get(item[0][:1].upper(), len(category_rank)),
            item[0][:1].upper(),
            (0, int(item[0][1:])) if item[0][1:].isdigit() else (1, item[0][1:]),
        ),
    )
    output("Available test cases:")
    grouped = {}
    for test_case_id, order_id in ordered:
        grouped.setdefault(test_case_id[:1].upper(), []).append(
            (test_case_id, order_id)
        )
    for category in sorted(
        grouped,
        key=lambda value: (category_rank.get(value, len(category_rank)), value),
    ):
        output(f"Category {category}:")
        for test_case_id, order_id in grouped[category]:
            output(f"  {test_case_id} (Database Order ID: {order_id})")

    selected = reader("Choose Test Case ID: ").strip().casefold()
    if not selected:
        raise ValueError("Test Case ID is required.")
    matches = [item for item in choices if item[0].casefold() == selected]
    if len(matches) != 1:
        raise ValueError("Invalid Test Case ID. Choose one of the listed scenarios.")
    return matches[0]


if __name__ == "__main__":
    if "--recover" in sys.argv:
        from recover_stale_runs import main as recovery_main

        recovery_main()
    else:
        main()
