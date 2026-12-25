"""Cross-feature browser contracts using the in-process guest app and synthetic extension."""

import json

import pytest

import test_application_journey as tracker
import test_extension_journey as extension
import test_saved_searches as guest
from test_disclosed_evidence import index_disclosed_jobs

browser_app = guest.browser_app
journey = extension.journey
expect = guest.playwright.expect


@pytest.fixture
def browser(browser_app):
    # The popup fixture creates its own isolated context, not a nested Playwright runtime.
    return browser_app[0].context.browser


def test_profile_cannot_turn_advanced_filters_into_a_broader_email_alert(browser_app):
    page, requests = browser_app
    page.goto("https://ghostless.test/?q=engineer&experience=2-4")
    expect(page.locator("#experience")).to_have_value("2-4")
    page.get_by_role("navigation", name="Main").get_by_role("link", name="Profile").click()
    page.get_by_role("dialog", name="Profile").get_by_role("button", name="Email alerts").click()
    expect(page.locator("#searchAlert")).to_be_hidden()
    expect(page.locator("#savedSearchStatus")).to_contain_text("Save this search to keep all filters")
    expect(page.locator("#experience")).to_have_value("2-4")
    expect(page.locator("#searchInput")).to_have_value("engineer")
    assert not any("/api/alerts/" in url for url in requests)


def test_popup_download_requires_review_and_cannot_replace_private_tracker_data(browser_app, journey):
    page, _ = browser_app
    source, popup = journey()
    expect(popup.locator(".dates-grid")).to_contain_text("2025-01-01")
    popup.locator("#contactBtn").click()
    popup.get_by_label("Email", exact=True).fill("private-contact@example.test")
    popup.locator("#backBtn").click()
    popup.locator("#saveTab").click()
    title = "Payments Engineer \u2014 Z\u00fcrich"
    popup.get_by_label("Job title").fill(title)
    popup.get_by_label("Location (optional)").fill("Remote")
    popup.locator("#saveForm button").click()
    popup.locator(".saved-job button").first.click()
    expect(popup.locator(".saved-job")).to_contain_text("Marked applied")
    with source.expect_download() as pending:
        popup.locator("#exportJobs").click()
    filename = pending.value.suggested_filename
    raw = pending.value.path().read_bytes()
    assert filename == "ghostless-saved-jobs.json"
    assert json.loads(raw.decode("utf-8")) == {
        "format": "ghostless-saved-jobs", "version": 1,
        "jobs": [{"title": title, "company": "Acme", "url": extension.CANONICAL, "location": "Remote"}],
    }
    assert source.evaluate("fixture.submits") == 0

    tracker.seed(page, {})
    traffic = []
    page.on("request", lambda req: traffic.append(req.url + (req.post_data or "")))

    def review():
        page.locator("#importChrome").click()
        dialog = page.locator("#trackerImport")
        dialog.locator('input[type="file"]').set_input_files({
            "name": filename, "mimeType": "application/json", "buffer": raw,
        })
        return dialog

    dialog = review()
    expect(dialog.get_by_role("checkbox")).to_be_checked()
    expect(dialog).to_contain_text(title)
    expect(dialog).to_contain_text(extension.CANONICAL)
    assert tracker.stored(page) == {}
    dialog.get_by_role("button", name="Import selected").click()
    expect(dialog).to_be_hidden()
    [(key, saved)] = tracker.stored(page).items()
    assert saved["status"] == "SAVED" and saved["job"]["url"] == extension.CANONICAL
    editor = tracker.edit(page, key)
    editor.get_by_label("Private browser notes").fill("LOCAL_TRACKER_ONLY")
    tracker.save(editor)
    before = tracker.stored(page)
    assert before[key]["notes"] == "LOCAL_TRACKER_ONLY"
    again = review()
    expect(again).to_contain_text("Duplicate posting")
    expect(again.get_by_role("button", name="Import selected")).to_be_disabled()
    again.get_by_role("button", name="Cancel").click()
    expect(page.locator("#cnt-tracker")).to_have_text("1")
    assert tracker.stored(page) == before
    assert not any("/api/" in req or "LOCAL_TRACKER_ONLY" in req or "greenhouse.io" in req for req in traffic)


def test_hide_applied_follows_recorded_applications_not_assumed_stages(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    one, two = page.evaluate("async () => (await import('/static/js/core.js')).S.loadedJobs.slice(0, 2)")
    applied, skipped = one["job_hash"], two["job_hash"]
    tracker.seed(page, {applied: {"status": "APPLIED", "job": one}, skipped: {"status": "SAVED", "job": two}})
    for key in (applied, skipped):
        status = tracker.row(page, key).get_by_role("combobox")
        status.select_option("OFFER")
        expect(status).to_have_value("OFFER")
    page.goto("https://ghostless.test/?freshness=no_ghost")
    expect(tracker.row(page, applied)).to_be_visible()
    page.locator("#filtersPanel > summary").click()
    page.locator("#hideApplied").check()
    expect(tracker.row(page, applied)).to_have_count(0)
    expect(tracker.row(page, skipped)).to_be_visible()
    assert {entry["status"] for entry in tracker.stored(page).values()} == {"OFFER"}


def test_imported_feed_requirements_reach_local_resume_comparison(browser_app):
    page, _ = browser_app
    index_disclosed_jobs()
    traffic = []
    page.on("request", lambda req: traffic.append(req.url + (req.post_data or "")))
    page.goto("https://ghostless.test/?q=Quasar&experience=2-4&salary_currency=USD&salary_min=81000&salary_max=87000")
    rows = page.locator(".opening-list .job-card")
    expect(rows).to_have_count(2)
    row = rows.filter(has_text="Software Engineer, Ledger")
    guest.open_resume(page)
    page.locator("#resumeTextarea").fill("LOCAL_RESUME_ONLY Python")
    page.locator('[data-command="apply-resume"]').click()
    row.locator(".match-summary").click()
    rank = page.locator("#sheet .match-rank")
    rank.locator("summary").click()
    expect(rank).to_contain_text("Listings scored together: 2")
    evidence = page.locator("#prepEvidence")
    skills = evidence.locator("dl > div")
    required = skills.filter(has=page.get_by_text("Required", exact=True))
    expect(required).to_contain_text("In resume text: python")
    expect(required).to_contain_text("Not found in resume text: sql")
    preferred = skills.filter(has=page.get_by_text("Preferred", exact=True))
    expect(preferred).to_contain_text("Not found in resume text: kubernetes, terraform")
    expect(evidence.locator("[data-min-years]")).to_have_attribute("data-min-years", "2")
    assert not any("LOCAL_RESUME_ONLY" in req for req in traffic)
