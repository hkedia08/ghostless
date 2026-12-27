"""Listing evidence from isolated public rows and the in-process guest browser."""

import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

import test_saved_searches as guest
import test_seo as public
from jobos import live_index as live, seo
from jobos.db import get_conn

browser_app = guest.browser_app
live_index = public.live_index
expect = guest.playwright.expect
NOW = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)


def _stamp(days):
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _listing(**fields):
    row = dict(job_hash="evidence", company_name="Example Labs", ats_type="ashby", title="Engineer",
               location="London", url="https://jobs.example.test/posting/42", status="NEW",
               first_published_at=_stamp(20), updated_at=_stamp(5), first_seen_at=_stamp(7),
               last_seen_at=_stamp(2), source_last_checked_at=_stamp(2), date_known=1,
               days_open=18, freshness_tier="ACTIVE", source_health_ok=1, source_truncated=0,
               source_fail_streak=0, source_retained=0, source_window_unknown=0,
               reappearance_count=0, lineage_repost_count=0, salary_text="USD 120k + equity",
               description_snippet="Requirements: 3 years of Go.")
    return {**row, **fields}


def _open(page, *rows):
    page.route("**/api/jobs?**", lambda route: route.fulfill(json={
        "mode": "live_index", "items": rows, "total": len(rows), "page_size": 40,
    }))
    guest.open_app(page)


def test_history_separates_this_id_from_matches_updates_and_employer_dates(browser_app):
    page, _ = browser_app
    job = _listing(source_last_checked_at=_stamp(1), lineage_first_seen_at=_stamp(55), lineage_repost_count=1, reappearance_count=2,
                   relisted_count=3, updated_at_changes=4, repost_count=1)
    _open(page, job)
    panel = page.locator("#inspector")
    expect(panel.locator(".listing-timeline dd")).to_have_text([_stamp(n)[:10] for n in (20, 5, 2, 7)])
    expect(panel).to_contain_text("USD 120k + equity")
    history = panel.locator(".history-note")
    expect(history.locator("p").first).to_be_hidden()
    expect(history.locator("summary")).to_contain_text("Same ID reappeared 2")
    expect(history.locator("summary")).to_contain_text("Possible repost")
    history.locator("summary").click()
    expect(history).to_contain_text("Earliest match: " + _stamp(55)[:10])
    expect(history).to_contain_text("at least 24h: 4")
    page.evaluate("navigator.clipboard.writeText = async text => { window.receipt = text; }")
    panel.get_by_role("button", name="Copy X-Ray Receipt").click()
    receipt = page.evaluate("window.receipt")
    assert f"Employer posted: {_stamp(20)[:10]}" in receipt
    assert f"First observed by Ghostless: {_stamp(7)[:10]}" in receipt
    assert f"Last successful verification: {_stamp(2)[:10]}" in receipt
    assert f"Latest board attempt: {_stamp(1)[:10]}" in receipt


def test_failure_and_tied_partial_windows_never_verify_a_retained_listing(browser_app):
    page, _ = browser_app
    job = _listing(ats_type="workday", first_published_at="", updated_at="", posted_at="Posted Today",
                   days_open=0, freshness_tier="FRESH", source_health_ok=0, source_truncated=1,
                   source_fail_streak=1, source_retained=1, source_last_checked_at=_stamp(1))
    _open(page, job)
    panel = page.locator("#inspector")
    expect(panel).to_contain_text("Latest source check failed")
    expect(panel.locator(".listing-timeline dd").first).to_have_text("Unknown")
    expect(panel.locator(".listing-timeline")).not_to_contain_text(_stamp(1)[:10])
    expect(panel).not_to_contain_text("Last verified")
    expect(panel).to_contain_text("Last seen in employer feed: " + _stamp(2)[:10])
    expect(panel).to_contain_text("Latest board attempt: " + _stamp(1)[:10])
    job.update(source_fail_streak=0, source_last_checked_at=job["last_seen_at"])
    for unknown, retained, message in [(1, 1, "Unable to confirm"), (0, 1, "Not seen in the latest partial check"),
                                       (0, 0, "Partial feed coverage")]:
        job.update(source_window_unknown=unknown, source_retained=retained)
        guest.open_app(page)
        expect(panel).to_contain_text(message)
        expect(panel.locator(".listing-timeline dt", has_text="Last verified")).to_have_count(1 - retained)
    job.update(last_seen_at="2999-01-01T00:00:00Z", source_last_checked_at="2999-01-01T00:00:00Z")
    guest.open_app(page)
    expect(panel).not_to_contain_text("2999-01-01")
    expect(panel).to_contain_text("Source verification unavailable")


@pytest.mark.parametrize("browser_app", ["demo"], indirect=True)
def test_example_drawer_has_no_real_history_compensation_or_receipt(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    page.get_by_role("button", name="Date evidence").first.click()
    sheet = page.locator("#sheet")
    expect(sheet).to_contain_text("Example only")
    expect(sheet).to_contain_text("Dates and salary are synthetic")
    expect(sheet.locator(".listing-timeline, .t-sal, .xray-details, .check-form")).to_have_count(0)
    expect(sheet.locator("[data-event=apply], [data-event=referral_click], [data-dm], #draftFromDetail")).to_have_count(0)


def test_saved_comparison_is_local_bound_to_the_observation_and_escaped(browser_app):
    page, _ = browser_app
    row = _listing()
    _open(page, row)
    page.get_by_role("button", name="Date evidence").click()
    page.locator("#jobNotes").fill("private fixture note")
    expect(page.locator("#jobNotesStatus")).to_have_text("Note saved.")
    page.keyboard.press("Escape")

    def entry():
        return page.evaluate("key => JSON.parse(localStorage.getItem(key)).evidence", guest.TRACKER_KEY)

    original = entry()
    row.update(last_seen_at=_stamp(1), source_last_checked_at=_stamp(1), salary_text="USD 135k + equity",
               description_snippet="Our team. Requirements: <b>5</b> years of Go.")
    guest.open_app(page)
    change = page.locator("#inspector .xray-comparison")
    change.locator("summary").click()
    expect(change.locator("dd").first).to_contain_text("USD 120k + equity")
    expect(change.locator("dd").last).to_contain_text("Requirements: <b>5</b> years of Go.")
    expect(change.locator("b")).to_have_count(0)
    refreshed = entry()
    assert {**refreshed, "job": original["job"]} == original
    page.evaluate("navigator.clipboard.writeText = async text => { window.receipt = text; }")
    page.get_by_role("button", name="Copy X-Ray Receipt").click()
    receipt = page.evaluate("window.receipt")
    assert "private fixture note" not in receipt and "USD 120k" not in receipt
    page.set_viewport_size({"width": 360, "height": 800})
    page.locator(".role-btn").click()
    expect(page.locator("#sheet .xray-comparison")).to_contain_text("USD 135k")
    row.update(source_health_ok=0, source_fail_streak=1, source_retained=1, source_last_checked_at=_stamp(0))
    guest.open_app(page)
    page.locator(".role-btn").click()
    expect(page.locator("#sheet .xray-comparison")).to_have_count(0)
    assert entry() == refreshed


def test_offer_keeps_local_disclosure_but_saved_timeline_does_not_claim_verification(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    saved = {"status": "OFFER", "notes": "Only in this browser", "job": _listing(),
             "applicationEvidence": {"applied": True}, "journey": {"rounds": [], "recruiter": "PRIVATE_PERSON"}}
    page.evaluate("([k, entry]) => localStorage.setItem(k, JSON.stringify({evidence: entry}))", [guest.TRACKER_KEY, saved])
    _open(page, _listing(last_seen_at=_stamp(1), source_last_checked_at=_stamp(1), salary_text="USD 135k + equity"))
    expect(page.locator("#inspector .xray-comparison")).to_contain_text("USD 120k")
    page.locator("#navTracker").click()
    page.get_by_role("button", name="Review link", exact=True).click()
    timeline = page.locator("#trackerEditor .listing-timeline")
    expect(timeline.locator("dd")).to_have_text([_stamp(n)[:10] for n in (20, 5, 1, 7)])
    expect(timeline).to_contain_text("Last recorded")
    expect(timeline).not_to_contain_text("Last verified")
    expect(timeline.locator(".age-track")).to_have_count(0)
    entry = page.evaluate("key => JSON.parse(localStorage.getItem(key)).evidence", guest.TRACKER_KEY)
    assert {**entry, "job": saved["job"]} == saved
    assert entry["job"]["previousDisclosure"]["pay"] == "USD 120k + equity"


def test_no_deltas_from_snippet_churn_incomplete_checks_or_changed_identity(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    prior, rows = {}, []
    for key, old, new in [
        ("clipped", {"salary_text": "USD 120k" + " x" * 26,
                     "description_snippet": ". Requirements: Go.".rjust(480, "x")},
         {"salary_text": "USD 140k" + " x" * 26}),
        ("preview", {"salary_text": "", "description_snippet": "We use Go."}, {"description_snippet": "We use Rust."}),
        ("units", {}, {"salary_text": "EUR 140k + equity", "description_snippet": "Minimum qualifications: Rust."}),
        ("retained", {"source_retained": 1}, {}),
        ("mismatch", {"source_last_checked_at": _stamp(1)}, {}),
        ("partial", {}, {"source_health_ok": 0, "source_truncated": 1}),
        ("moved", {}, {"url": "https://jobs.example.test/posting/43"}),
        ("returned", {}, {"reappearance_count": 1}),
        ("replayed", {}, {"last_seen_at": _stamp(2), "source_last_checked_at": _stamp(2)}),
    ]:
        saved = _listing(job_hash=key, title="Engineer " + key)
        prior[key] = {"status": "SAVED", "job": {**saved, **old}}
        rows.append({**saved, "last_seen_at": _stamp(1), "source_last_checked_at": _stamp(1),
                     "salary_text": "USD 140k + equity", "description_snippet": "Requirements: Rust.", **new})
    page.evaluate("([key, data]) => localStorage.setItem(key, JSON.stringify(data))", [guest.TRACKER_KEY, prior])
    _open(page, *rows)
    for row in rows:
        page.locator(f'.job-card[data-job="{row["job_hash"]}"] .role-btn').click()
        expect(page.locator("#inspector h3")).to_have_text(row["title"])
        expect(page.locator("#inspector .xray-comparison")).to_have_count(0)


def test_activity_counts_requisitions_not_preview_cards_and_withholds_failed_history(live_index, monkeypatch):
    board = next(b for b in live.load_public_catalog() if b["name"] == "Stripe")
    monkeypatch.setattr(live, "utc_now", lambda: _stamp(0))
    rows = [dict(title="Engineer", location="London", url=f"https://jobs.example.test/{i}",
                 external_job_id=str(i), first_published_at=posted, salary_text="USD 140k" if i == 2 else "")
            for i, posted in enumerate([_stamp(1), _stamp(20), ""])]
    live._persist_batch_results([(board, rows, True)])
    points = [[_stamp(i)[:10], 0.0, 3] for i in range(6, -1, -1)]
    with closing(get_conn()) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO company_history_cache VALUES ('stripe',NULL,2,NULL,3,2,1,0,?,?)",
                     (json.dumps(points), _stamp(0)[:10]))
    seo.rebuild_seo_snapshot()
    page = live_index.get("/companies/stripe").text
    assert "Showing 1 of 3" in page and "3 of 3 indexed" in page
    assert "1 of 3 seen" in page and "1 of 2 dated listings" in page
    assert "3 first seen" in page and "2 disappeared" in page and "net +1 listing IDs" in page
    assert "Median time-to-close" not in page and "not hires or replies" in page
    assert not any(key.startswith("_") for key in live_index.get("/api/companies/stripe").json())
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE company_history_cache SET updated_at=? WHERE company_slug='stripe'", (_stamp(1)[:10],))
    seo.rebuild_seo_snapshot()
    assert "3 first seen" not in live_index.get("/companies/stripe").text
    monkeypatch.setattr(live, "utc_now", lambda: (NOW + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    live._persist_batch_results([({**board, "truncated": True}, rows[:1], True)])
    seo.rebuild_seo_snapshot()
    partial = live_index.get("/companies/stripe").text
    assert "1 of 3 indexed listings seen" in partial and "Trends withheld" in partial
    live._persist_batch_results([(board, [], False)])
    seo.rebuild_seo_snapshot()
    failed = live_index.get("/companies/stripe").text
    assert "Recent listing activity unavailable" in failed and "3 first seen" not in failed

@pytest.mark.parametrize("width", [390, 1366])
def test_detail_labels_employer_context_once_without_a_match_claim(browser_app, width):
    page, _ = browser_app
    page.set_viewport_size({"width": width, "height": 860})
    _open(page, _listing(domain="ML Model Inference <b data-probe>x</b>", department="Brand", title="Brand Designer"))
    if width < 1024:
        page.locator('[data-job="evidence"]').get_by_role("button", name="Date evidence").click()
    panel = page.locator("#sheet" if width < 1024 else "#inspector")
    context = panel.get_by_label("Listing context, not job requirements")
    expect(context).to_have_count(1)
    expect(context.locator("dt")).to_have_text(["Employer industry", "Department"])
    expect(context.locator("dd")).to_have_text(["ML Model Inference <b data-probe>x</b>", "Brand"])
    expect(panel.locator("[data-probe]")).to_have_count(0)
    expect(panel.get_by_text("Brand", exact=True)).to_have_count(1)
    expect(context).not_to_contain_text("match")
    context.evaluate("el => el.closest('#sheet, #inspector').getAnimations({subtree: true}).forEach(a => a.finish())")
    assert context.evaluate("el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth")
