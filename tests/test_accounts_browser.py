"""End-to-end account UX in Chromium against real local servers (app + isolated OIDC provider).

Both servers bind to loopback only; job data is synthetic and the account database is a
disposable SQLite file. Requires the optional Playwright package and its Chromium browser.
"""

from __future__ import annotations

import os
import re
import socket
import threading
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
pytest.importorskip("authlib")

import uvicorn  # noqa: E402

from jobos.saas import billing, email, inbox  # noqa: E402
from jobos.saas.routes import RUNTIME  # noqa: E402
from jobos.server import app  # noqa: E402
from oidc_test_provider import RunningProvider  # noqa: E402
from test_accounts import _seed_index, add_listing  # noqa: E402

expect = playwright.expect
GUEST_NOTE = "guest-only private note"


@pytest.fixture()
def live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _seed_index(tmp_path, monkeypatch)
    with RunningProvider() as provider, socket.socket() as listener:
        # Reserve the browser origin through startup; releasing the port lets another server claim it.
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        origin = f"http://localhost:{port}"
        provider.state.register("ghostless-e2e", "e2e-secret", origin + "/auth/callback")
        for key in list(os.environ):
            if key.startswith("SAAS_"):
                monkeypatch.delenv(key)
        monkeypatch.setenv("SAAS_ENABLED", "1")
        monkeypatch.setenv("SAAS_OIDC_ISSUER", provider.state.issuer)
        monkeypatch.setenv("SAAS_OIDC_CLIENT_ID", "ghostless-e2e")
        monkeypatch.setenv("SAAS_OIDC_CLIENT_SECRET", "e2e-secret")
        monkeypatch.setenv("SAAS_PUBLIC_ORIGIN", origin)
        monkeypatch.setenv("SAAS_DATABASE_URL", "sqlite:///" + str(tmp_path / "accounts.db"))
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 15
            while not server.started:
                assert thread.is_alive() and time.time() < deadline, "app did not start"
                time.sleep(0.05)
            assert RUNTIME.ready, RUNTIME.problems
            with playwright.sync_playwright() as pw:
                browser = pw.chromium.launch()
                yield browser, origin
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)


def new_page(browser, origin, *, width=1280, height=900):
    context = browser.new_context(viewport={"width": width, "height": height})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda msg: errors.append(msg.text) if re.search(
        r"content.security.policy|violates.*directive|refused to (load|connect|execute|apply)", msg.text, re.I
    ) else None)
    page.add_init_script("""document.addEventListener('securitypolicyviolation', e =>
        console.error('Content Security Policy: ' + e.violatedDirective))""")
    page.goto(origin + "/")
    expect(page.locator("#accountBtn")).to_be_visible()
    return page, errors


def sign_in(page, subject: str):
    page.locator("#accountBtn").click()
    expect(page.get_by_role("heading", name="Test identity provider")).to_be_visible()
    page.get_by_label("Test user ID").fill(subject)
    page.get_by_role("button", name="Continue").click()
    expect(page.locator("#wsTab")).to_be_visible()


def onboard(page, name: str, *, pause=False):
    sheet = page.locator("#sheet")
    expect(sheet.get_by_text("Welcome to your workspace")).to_be_visible()
    focused = "document.activeElement && (document.activeElement.id || document.activeElement.outerHTML.slice(0, 120))"
    assert page.evaluate("document.getElementById('sheet').contains(document.activeElement)"), page.evaluate(focused)
    sheet.get_by_label("Display name (optional)").fill(name)
    checks = sheet.get_by_label("Yes, check my saved scouts in the background and add new matches to my inbox")
    expect(checks).to_be_checked()
    if pause:
        checks.uncheck()
    sheet.get_by_role("button", name="Get started").click()
    expect(page.locator("#heroStrip")).to_contain_text(f"Welcome back, {name}")


def no_horizontal_overflow(page):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")


def test_mobile_apply_stays_above_fold_with_accounts(live):
    browser, origin = live
    page, errors = new_page(browser, origin, width=390, height=844)
    page.emulate_media(reduced_motion="reduce")

    def check_openings():
        expect(page.locator("#resultMeta")).to_contain_text("matching roles")
        no_horizontal_overflow(page)
        apply = page.locator("#main .apply-link").first.bounding_box()
        assert apply["y"] + apply["height"] <= 760

    check_openings()
    sign_in(page, "mobile-openings")
    onboard(page, "Mobile user")
    page.locator('[data-view="jobs"]').click()
    check_openings()
    assert not errors, errors


@pytest.mark.parametrize("width", [390, 1366])
def test_trust_pages_theme_guest_and_signed_in_workspace(live, width, monkeypatch):
    browser, origin = live
    page, errors = new_page(browser, origin, width=width)
    theme = page.locator("html").get_attribute("data-theme")
    page.locator("#themeBtn").click()
    changed = "dark" if theme == "light" else "light"
    expect(page.locator("html")).to_have_attribute("data-theme", changed)
    for path in ("pricing", "privacy", "terms"):
        page.locator(f'footer a[href="/{path}"]').click()
        expect(page.locator("h1")).to_be_visible()
        expect(page.locator("html")).to_have_attribute("data-theme", changed)
        no_horizontal_overflow(page)
        if path == "pricing":
            expect(page.locator("#notice")).to_contain_text("Pro billing coming soon")
            expect(page.locator("#actions button")).to_have_count(0)
        page.locator("#themeBtn").click()
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        no_horizontal_overflow(page)
        page.locator("#themeBtn").click()
    page.get_by_label("Ghostless home").click()
    monkeypatch.setattr(RUNTIME.db, "email", email.Config("resend", "from@example.com", key="re_example"))
    sent = []
    monkeypatch.setattr(email, "send", lambda cfg, to, subject, body: sent.append((to, body)))
    sign_in(page, "plan-ui")
    onboard(page, "Sam")
    page.locator("#accountBtn").click()
    expect(page.get_by_role("heading", name="Free plan")).to_be_visible()
    page.get_by_label("Notification email").fill("sam@example.com")
    expect(page.get_by_label("Email me a digest")).not_to_be_checked()
    expect(page.get_by_label("Email me a digest")).to_be_disabled()
    page.get_by_role("button", name="Save preferences").click()
    page.get_by_role("button", name="Verify email").click()
    expect(page.locator("[data-wsform=profile]")).to_contain_text("verification link")
    recipient, body = sent.pop()
    assert recipient == "sam@example.com"
    page.goto(body.splitlines()[1])
    expect(page.locator("#toast")).to_contain_text("Email verified")
    assert "#verify" not in page.url
    page.get_by_label("Email me a digest").check()
    page.get_by_role("button", name="Save preferences").click()
    expect(page.locator("[data-wsform=profile]")).to_contain_text("Preferences saved")
    page.get_by_role("button", name="Send test email").click()
    expect(page.locator("[data-wsform=profile]")).to_contain_text("accepted for delivery")
    assert [recipient for recipient, _ in sent] == ["sam@example.com"]
    no_horizontal_overflow(page)
    monkeypatch.setattr(RUNTIME.db, "billing", billing.Config(True, "stripe", "sk_test_demo", "whsec_demo", "price_demo"))
    page.goto(origin + "/pricing")
    expect(page.get_by_role("button", name="Upgrade to Pro")).to_be_visible()
    no_horizontal_overflow(page)
    page.route("https://checkout.example.test/**", lambda route: route.fulfill(body="Provider checkout"))
    monkeypatch.setattr(billing, "_start", lambda *args: ("https://checkout.example.test/pay", None))
    page.get_by_role("button", name="Upgrade to Pro").click()
    expect(page).to_have_url("https://checkout.example.test/pay")
    with RUNTIME.db.tx() as tx:
        tx.run("UPDATE subscriptions SET status = 'active', subscription_id = 'sub_demo', customer_id = 'cus_demo',"
               " checkout_expires_at = NULL, current_period_end = '2099-01-01T00:00:00Z', last_event_at = '2025-01-01T00:00:00Z'")
    page.goto(origin + "/pricing")
    expect(page.get_by_role("button", name="Manage billing")).to_be_visible()
    page.goto(origin + "/?workspace=profile")
    expect(page.get_by_role("heading", name="Pro plan")).to_be_visible()
    expect(page.get_by_label("Notification email")).to_have_value("sam@example.com")
    no_horizontal_overflow(page)
    monkeypatch.setattr(billing, "_post", lambda *args: {"id": "sub_demo", "cancel_at_period_end": True})
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Cancel renewal").click()
    expect(page.locator("#main")).to_contain_text("Renewal canceled")
    assert not errors, errors


def test_account_journey_two_customers_sync_conflict_logout_and_delete(live):
    browser, origin = live
    desktop, desktop_errors = new_page(browser, origin)
    expect(desktop.locator("#wsTab")).to_be_hidden()
    desktop.evaluate(f"""localStorage.setItem('ghostless_tracker_v3', JSON.stringify({{
        'guest-job': {{status: 'SAVED', notes: '{GUEST_NOTE}', job: null, updatedAt: 1}}}}))""")
    uploads: list[str] = []
    desktop.on("request", lambda r: uploads.append(r.post_data or "") if r.method != "GET" else None)

    sign_in(desktop, "alice")
    onboard(desktop, "Alice", pause=True)
    expect(desktop.locator("#accountBtn")).to_have_text("Alice")

    # Alice explicitly paused checks during onboarding.
    expect(desktop.get_by_label("Turn on background checks so my scouts set a baseline and new verified matches reach my inbox")).not_to_be_checked()
    desktop.get_by_label("Required phrases").fill("engineer")
    desktop.get_by_label("Show ages").select_option("all")
    desktop.get_by_role("button", name="Save scout", exact=True).click()
    card = desktop.locator("#main article", has_text="Requires: engineer")
    expect(card.locator(".ws-badge")).to_have_text("Checks off")
    expect(card).to_contain_text("Not checked: background checks are off")
    expect(card).not_to_contain_text("Baseline set")

    # Opting in from the scouts view, then checking, records a baseline; the inbox starts honestly empty.
    desktop.get_by_role("button", name="Turn on background checks").click()
    expect(card.locator(".ws-badge")).to_have_text("Waiting for first check")
    card.get_by_role("button", name="Check now").click()
    expect(card).to_contain_text("Baseline set with")
    card.get_by_role("button", name="Pause").click()
    expect(card.locator(".ws-badge")).to_have_text("Paused")
    expect(card).to_contain_text("Paused: this scout is not checked. Resume it")
    expect(card).not_to_contain_text("Baseline set")
    card.get_by_role("button", name="Resume").click()
    expect(card.locator(".ws-badge")).to_have_text("Watching")
    desktop.locator('[data-ws="tab"][data-tab="inbox"]').click()
    expect(desktop.locator("#main")).to_contain_text("No new matches yet")

    # A new verified listing arrives in the live index; the background check finds it once.
    add_listing("e2e-new-role", "Staff Platform Engineer")
    inbox.run_due_checks(RUNTIME.db, interval=timedelta(seconds=0))
    inbox.run_due_checks(RUNTIME.db, interval=timedelta(seconds=0))
    desktop.locator('[data-ws="refresh"]').click()
    item = desktop.locator("article.ws-item")
    expect(item).to_have_count(1)
    expect(item).to_contain_text("Staff Platform Engineer")
    expect(item.locator(".ws-badge")).to_have_text("New")
    expect(desktop.locator("#cnt-inbox")).to_have_text("1")
    item.get_by_role("button", name="Track").click()
    expect(item.get_by_text("Tracked")).to_be_visible()
    item.get_by_role("button", name="Mark read").click()
    expect(desktop.locator("#cnt-inbox")).to_have_text("")

    desktop.locator('[data-ws="tab"][data-tab="tracked"]').click()
    role = desktop.locator("#main article", has_text="Staff Platform Engineer")
    role.get_by_label("Status").select_option("APPLIED")
    role.get_by_label("Private note").fill("Phone screen Tuesday")
    role.get_by_role("button", name="Save", exact=True).click()
    expect(desktop.locator("#toast")).to_have_text("Saved")

    # Same person on a phone: the workspace resumes without onboarding again.
    phone, phone_errors = new_page(browser, origin, width=390, height=844)
    sign_in(phone, "alice")
    expect(phone.locator("#toast")).to_contain_text("Signed in")
    expect(phone.locator("#sheet")).not_to_have_class(re.compile(r"\bopen\b"))
    phone.locator("#wsTab").click()
    phone.locator('[data-ws="tab"][data-tab="tracked"]').click()
    phone_role = phone.locator("#main article", has_text="Staff Platform Engineer")
    expect(phone_role.get_by_label("Private note")).to_have_value("Phone screen Tuesday")
    no_horizontal_overflow(phone)

    # Conflict: the phone edits first; the stale desktop edit is not silently overwritten.
    phone_role.get_by_label("Private note").fill("Onsite next week")
    phone_role.get_by_role("button", name="Save", exact=True).click()
    expect(phone.locator("#toast")).to_have_text("Saved")
    role.get_by_label("Private note").fill("Desktop edit")
    role.get_by_role("button", name="Save", exact=True).click()
    conflict = desktop.locator(".ws-conflict[role=alert]")
    expect(conflict).to_contain_text("Changed on another device")
    expect(conflict).to_contain_text("Onsite next week")
    conflict.get_by_role("button", name="Keep my edit").click()
    expect(desktop.locator("#toast")).to_have_text("Saved")
    expect(role.get_by_label("Private note")).to_have_value("Desktop edit")

    # A second customer sees none of Alice's data.
    other, other_errors = new_page(browser, origin, width=390, height=844)
    sign_in(other, "bob")
    onboard(other, "Bob", pause=True)
    other.locator('[data-ws="tab"][data-tab="inbox"]').click()
    expect(other.locator("#main")).to_contain_text("No scouts yet")
    other.locator('[data-ws="tab"][data-tab="tracked"]').click()
    expect(other.locator("#main")).to_contain_text("No tracked roles yet")
    assert "Phone screen" not in other.content() and "Desktop edit" not in other.content()
    # Bob opts in to background checks while saving his first scout (on a phone).
    other.locator('[data-ws="tab"][data-tab="scouts"]').click()
    other.get_by_label("Required phrases").fill("designer")
    other.get_by_label("Turn on background checks so my scouts set a baseline and new verified matches reach my inbox").check()
    other.get_by_role("button", name="Save scout", exact=True).click()
    bob_card = other.locator("#main article", has_text="Requires: designer")
    expect(bob_card.locator(".ws-badge")).not_to_have_text("Checks off")
    expect(bob_card).not_to_contain_text("background checks are off")
    no_horizontal_overflow(other)

    # Logout clears private views and keeps guest browser data intact.
    desktop.locator("#accountBtn").click()
    desktop.get_by_role("button", name="Sign out").click()
    expect(desktop.locator("#accountBtn")).to_have_text("Sign in")
    expect(desktop.locator("#wsTab")).to_be_hidden()
    expect(desktop.locator("#resultMeta")).to_contain_text("matching roles")
    assert "Desktop edit" not in desktop.content() and "Phone screen" not in desktop.content()
    assert GUEST_NOTE in desktop.evaluate("localStorage.getItem('ghostless_tracker_v3')")
    assert not any(GUEST_NOTE in body for body in uploads)

    # Confirmed deletion on the phone removes Alice's account; Bob is unaffected.
    phone.locator("#accountBtn").click()
    phone.get_by_text("Delete my Ghostless data", exact=True).click()
    phone.get_by_role("button", name="Delete permanently").click()
    expect(phone.locator("#main [data-wsform=delete] [data-status]")).to_contain_text("exactly to confirm")
    phone.get_by_label("to confirm").fill("delete my ghostless data")
    phone.get_by_role("button", name="Delete permanently").click()
    expect(phone.locator("#accountBtn")).to_have_text("Sign in")
    expect(phone.locator("#toast")).to_contain_text("permanently deleted")
    with RUNTIME.db.tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM accounts")["n"] == 1
        assert tx.one("SELECT COUNT(*) AS n FROM tracked_roles")["n"] == 0
    other.reload()
    expect(other.locator("#accountBtn")).to_have_text("Bob")

    assert not desktop_errors and not phone_errors and not other_errors, (desktop_errors, phone_errors, other_errors)


def test_outcome_insights_requires_consent_and_allows_withdrawal(live, monkeypatch):
    from jobos import live_index
    from jobos.saas import outcome_insights

    browser, origin = live
    page, errors = new_page(browser, origin, width=390, height=844)
    sign_in(page, "pilot-user")
    onboard(page, "Fixture")
    page.locator("#accountBtn").click()
    expect(page.get_by_role("button", name="Sign out")).to_be_visible()
    panel = page.locator("#wsOutcomeInsights")
    expect(panel).to_have_count(0)

    at = outcome_insights.now() + timedelta(days=8)
    monkeypatch.setattr(outcome_insights, "now", lambda: at)
    monkeypatch.setenv("SAAS_OUTCOME_INSIGHTS", "1")
    with monkeypatch.context() as catalog:
        catalog.setattr(live_index, "load_public_catalog", lambda: [{"name": "Fable Labs"}])
        RUNTIME.db.migrate()
    posts = []
    page.on("request", lambda r: posts.append(r.post_data_json)
            if r.method == "POST" and r.url == origin + "/api/me/outcome-insights" else None)
    page.goto(origin + "/?workspace=profile")
    panel.locator(":scope > summary").press("Enter")
    panel.get_by_text("Share an invitation (optional)").click()
    panel.get_by_role("combobox", name="Employer").select_option("fable-labs")
    panel.get_by_role("combobox", name="Time from application").select_option("week")
    consent = panel.get_by_role("checkbox")
    expect(consent).not_to_be_checked()
    no_horizontal_overflow(page)
    submit = panel.get_by_role("button", name="Share this report")
    submit.click()
    assert not posts
    consent.check()
    submit.click()
    withdraw = panel.get_by_role("button", name=f"Withdraw {at:%Y-%m} report")
    expect(withdraw).to_be_visible()
    no_horizontal_overflow(page)
    withdraw.click()
    expect(panel.get_by_role("status")).to_have_text("Report withdrawn.")
    expect(withdraw).to_have_count(0)
    assert [body["action"] for body in posts] == ["share", "withdraw"]
    page.get_by_role("button", name="Sign out").click()
    expect(panel).to_have_count(0)
    assert not errors, errors


def test_workspace_moves_while_profile_is_open(live, monkeypatch):
    browser, origin = live
    page, errors = new_page(browser, origin, width=390, height=844)
    sign_in(page, "moving-host")
    onboard(page, "Local fixture")
    page.locator("#accountBtn").click()
    expect(page.get_by_role("button", name="Sign out")).to_be_visible()
    # Keep the development cookie name stable, as it would be between two HTTPS hosts.
    monkeypatch.setattr(RUNTIME, "config", replace(RUNTIME.config, public_origin="http://ghostless.localhost"))
    page.get_by_role("button", name="Sign out").click()
    expect(page.locator("#toast")).to_contain_text("Workspace moved")
    expect(page.locator("#wsTab")).to_be_hidden()
    expect(page.locator("#accountBtn")).to_have_text("Sign in")
    expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    assert "Local fixture" not in page.content()
    page.reload()
    expect(page.locator("#toast")).to_contain_text("Workspace moved")
    expect(page.locator("#wsTab")).to_be_hidden()
    assert not errors


def test_sign_in_is_optional_and_failures_are_explained(live):
    browser, origin = live
    page, errors = new_page(browser, origin)
    expect(page.locator("#accountBtn")).to_have_text("Sign in")
    page.locator("#accountBtn").click()
    page.get_by_role("button", name="Cancel").click()
    expect(page.locator("#toast")).to_contain_text("Sign-in was cancelled")
    expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    page.goto(origin + "/auth/callback?code=forged&state=forged")
    expect(page.locator("#toast")).to_contain_text("could not be completed")
    expect(page.locator("#wsTab")).to_be_hidden()
    assert not errors, errors
