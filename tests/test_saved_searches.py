"""Browser regressions using the real FastAPI app and isolated synthetic job data.

Requires the optional Playwright package and its Chromium browser.
All browser requests are routed in-process; no server or external service is used.
"""

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from fastapi.testclient import TestClient

from jobos import scout
from jobos.db import get_conn
from jobos.demo_seed import seed_demo_db
from jobos.server import app

playwright = pytest.importorskip("playwright.sync_api")

SEARCH_KEY = "ghostless_saved_searches_v1"
TRACKER_KEY = "ghostless_tracker_v3"
SCOUT_KEY = "ghostless_scout_v1"


@pytest.fixture()
def browser_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request):
    mode = getattr(request, "param", "live")
    demo = mode == "demo"
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "searches.db"))
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://ghostless.test")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("SAAS_ENABLED", "0")
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "0" if demo else "1")
    monkeypatch.setenv("JOBOS_DEMO", "1" if demo else "0")
    monkeypatch.setenv("JOBOS_DEMO_SESSIONS_DIR", str(tmp_path / "sessions"))
    seed_demo_db()
    conn = get_conn()
    rows = conn.execute("SELECT job_hash, company_name FROM jobs").fetchall() if not demo else []
    for row in rows:
        conn.execute(
            "UPDATE jobs SET url = ? WHERE job_hash = ?",
            (f"https://boards.greenhouse.io/{row['company_name'].lower()}/jobs/fixture-{row['job_hash']}", row["job_hash"]),
        )
    conn.commit()
    conn.close()
    with TestClient(app) as client, playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(has_touch=mode == "touch", is_mobile=mode == "touch")
        errors = []
        requests = []
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda msg: errors.append(msg.text) if "content security policy" in msg.text.lower() else None)

        def serve(route):
            url = urlsplit(route.request.url)
            if url.netloc != "ghostless.test":
                route.abort()
                return
            requests.append(route.request.url)
            response = client.request(
                route.request.method,
                url.path + ("?" + url.query if url.query else ""),
                content=route.request.post_data,
                headers={key: value for key, value in route.request.headers.items() if key in ("content-type", "origin")},
            )
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        context.route("**/*", serve)
        yield page, requests
        context.close()
        browser.close()
        assert not errors, errors


def open_app(page):
    with page.expect_response("**/api/jobs?**"):
        page.goto("https://ghostless.test/")
    playwright.expect(page.locator("#resultMeta")).to_contain_text("matching role")


def select_hyderabad(page, recent=True):
    page.get_by_role("textbox", name="Search openings").fill("Hyderabad")
    page.locator("#filtersPanel > summary").click()
    page.get_by_role("group", name="Location filter").get_by_role("button", name="India", exact=True).click()
    if recent:
        page.get_by_role("group", name="Freshness filter").get_by_role("button", name="Recent (0-3d)", exact=True).click()
    page.get_by_role("button", name="1 per company", exact=True).click()
    page.get_by_label("Company filter").select_option("Databricks")
    page.get_by_label("Sort openings").select_option("score")
    playwright.expect(page.locator("#resultMeta")).to_contain_text("1 matching role")


def open_resume(page):
    page.locator("#resumeBtn").click()


def test_search_submit_cancels_timer_and_coalesces_inflight_request(browser_app):
    page, requests = browser_app
    open_app(page)
    assert any("/api/companies?has_jobs=true&page_size=500" in url for url in requests)
    page.clock.install()
    with page.expect_response("**/api/jobs?q=Stripe&**"):
        page.evaluate("""() => {
            const field = document.getElementById('searchInput');
            field.value = 'Stripe';
            field.dispatchEvent(new Event('input', {bubbles:true}));
            field.form.querySelector('button[type=submit]').click();
        }""")
    playwright.expect(page.locator("#resultMeta")).to_contain_text("2 matching roles")
    page.clock.fast_forward(500)
    assert sum("/api/jobs?q=Stripe&" in url for url in requests) == 1
    pending = []
    page.route("**/api/jobs?q=Databricks&**", lambda route: pending.append(route))
    with page.expect_request("**/api/jobs?q=Databricks&**"):
        page.locator("#searchInput").fill("Databricks")
        page.clock.fast_forward(500)
    page.locator(".search-form button[type=submit]").click()
    assert len(pending) == 1
    pending[0].fallback()
    playwright.expect(page.locator("#resultMeta")).to_contain_text("2 matching roles")
    assert len(pending) == 1


def test_clear_during_search_waits_for_edit_or_url_handoff(browser_app):
    page, _ = browser_app
    open_app(page)
    search = page.locator("#searchInput")
    meta = page.locator("#resultMeta")
    initial = meta.inner_text()
    pending = []
    page.route("**/api/jobs?q=Stripe&**", lambda route: pending.append(route))
    page.clock.install()
    page.clock.pause_at(page.evaluate("Date.now() + 1000"))
    for paste_url in (False, True):
        with page.expect_request("**/api/jobs?q=Stripe&**"):
            search.fill("Stripe")
            search.press("Enter")
        search.clear()
        with page.expect_request_finished():
            pending.pop().fulfill(status=503, json={"detail": "Unavailable"})
        playwright.expect(meta).to_have_text("Loading openings...")
        if paste_url:
            # URL mode cancels the queued text search; the original request must still settle.
            search.fill("https://www.linkedin.com/jobs/view/123")
            search.press("Enter")
            playwright.expect(meta).to_have_text("Openings unavailable")
            playwright.expect(page.locator("#urlCheckStatus")).to_contain_text("Find the official job link")
        else:
            page.clock.fast_forward(500)
            playwright.expect(meta).to_have_text(initial)


def test_check_url_edits_invalidate_delayed_receipts_and_clear_errors(browser_app):
    page, _ = browser_app
    page.goto("https://ghostless.test/check")
    field = page.get_by_label("Job URL", exact=True)
    status = page.locator(".check-form [role=status]")
    button = page.get_by_role("button", name="Check real age")
    pending = []
    page.route("**/api/check-url", lambda route: pending.append(route))
    field.fill("https://boards.greenhouse.io/demo/jobs/123")
    with page.expect_request("**/api/check-url"):
        button.click()
    field.clear()
    playwright.expect(status).to_be_empty()
    playwright.expect(button).to_be_enabled()
    field.fill("https://boards.greenhouse.io/demo/jobs/456")
    with page.expect_request("**/api/check-url"):
        field.press("Enter")
    pending[1].fulfill(status=404, json={"detail": "Listing unavailable"})
    playwright.expect(status).to_have_text("Listing unavailable")
    with page.expect_request_finished():
        pending[0].fulfill(json={"path": "/"})
    field.clear()
    playwright.expect(status).to_be_empty()
    playwright.expect(page).to_have_url("https://ghostless.test/check")


def test_repeated_url_check_ignores_previous_failure_and_closed_drawer(browser_app):
    page, _ = browser_app
    page.set_viewport_size({"width": 375, "height": 812})
    open_app(page)
    pending = []
    page.route("**/api/check-url", lambda route: pending.append(route))
    search = page.locator("#searchInput")
    for _ in range(2):
        search.clear()
        search.fill("https://boards.greenhouse.io/demo/jobs/123")
        with page.expect_request("**/api/check-url"):
            search.press("Enter")
    with page.expect_request_finished():
        pending[0].fulfill(status=502, json={"detail": "Old failure"})
    playwright.expect(page.locator("#urlCheckStatus")).to_contain_text("Checking")
    playwright.expect(page.get_by_role("button", name="Check age")).to_be_disabled()
    pending[1].fulfill(status=404, json={"detail": "Current result"})
    playwright.expect(page.locator("#urlCheckStatus")).to_have_text("Current result")
    page.get_by_role("button", name="Date evidence").first.click()
    with page.expect_request("**/api/check-url"):
        page.get_by_role("button", name="Receipt Card").click()
    page.keyboard.press("Escape")
    with page.expect_request_finished():
        pending[2].fulfill(json={"path": "/check"})
    playwright.expect(page.get_by_role("button", name="Date evidence").first).to_be_focused()
    playwright.expect(page).to_have_url("https://ghostless.test/")


def test_workday_links_explain_indexed_date_evidence_without_lookups(browser_app):
    page, requests = browser_app
    page.set_viewport_size({"width": 390, "height": 844})
    url = "https://synthetic.wd5.myworkdayjobs.com/Test/job/Example/Engineer_R123"
    page.route("**/api/check-url", lambda route: pytest.fail("Unexpected URL check"))
    page.goto("https://ghostless.test/check?url=" + url)
    guide = page.locator(".check-guide")
    playwright.expect(guide).to_contain_text("Workday")
    for label in ("Job URL", "Search openings"):
        field = page.get_by_label(label, exact=True)
        field.fill(url)
        field.press("Enter")
        playwright.expect(guide).to_contain_text("Date evidence")
        playwright.expect(guide).to_contain_text("approximate")
        playwright.expect(guide).not_to_contain_text("Find the official job link")
        guide.get_by_role("link", name="Search Openings").click()
        playwright.expect(page.get_by_role("button", name="Date evidence").first).to_be_visible()
    assert not any("myworkdayjobs" in request for request in requests if "/api/" in request)


@pytest.mark.parametrize("browser_app,width", [("touch", 390), ("live", 1366)], indirect=["browser_app"])
def test_retained_link_recovery_and_exact_saved_posting_refresh(browser_app, width, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from jobos import live_index, scanner, seo

    page, requests = browser_app
    page.set_viewport_size({"width": width, "height": 844})
    page.emulate_media(reduced_motion="reduce")
    expect = playwright.expect
    board = next(b for b in live_index.load_public_catalog() if b["name"] == "NVIDIA")
    career = board["career_url"]
    now = datetime.now(UTC)
    url = "https://ghostless.test/?company=NVIDIA"

    def observe(hours, *tails):
        posts = [dict(title="Software Engineer", locationsText="Pune", postedOn="Posted Today",
                      externalPath=f"/job/Pune/{tail}") for tail in tails]
        jobs = scanner.parse_jobs_from_response("workday", board, {"jobPostings": posts}, 200, strict=True)
        with monkeypatch.context() as clock:
            clock.setattr(live_index, "utc_now", lambda: (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ"))
            live_index._persist_batch_results([({**board, "truncated": True}, jobs, True)])
        seo.rebuild_seo_snapshot()
        return jobs[0]["url"]

    original = observe(30, "Old_R-700002-1")
    page.goto(url)
    card = page.locator(".job-card").first
    expect(card.get_by_role("link", name="Direct Apply")).to_have_attribute("href", original)
    key = card.get_attribute("data-job")
    saved = page.locator(f'.job-card[data-job="{key}"]')
    saved.get_by_role("button", name="Save", exact=True).click()
    expect(saved.locator("[data-action=save]")).to_have_attribute("aria-pressed", "true")
    saved.get_by_role("button", name="Date evidence").click()
    page.locator("#jobNotes").fill("Private synthetic note")
    expect(page.locator("#jobNotesStatus")).to_have_text("Note saved.")
    page.keyboard.press("Escape")

    def entry():
        return page.evaluate("([store, key]) => JSON.parse(localStorage.getItem(store))[key]", [TRACKER_KEY, key])

    before = entry()
    other = observe(10, "Other_R-700002")
    page.goto(url + "&freshness=fresh_72h")
    expect(page.locator("#resultMeta")).to_contain_text("1 matching role")
    expect(saved).to_have_count(0)
    page.goto(url)
    expect(card.get_by_role("link", name="Direct Apply")).to_have_attribute("href", other)
    expect(saved).to_contain_text("Not seen in latest partial check")
    expect(saved).not_to_contain_text("FRESH")
    expect(saved.get_by_role("link", name="Direct Apply")).to_have_count(0)
    assert entry() == before
    review = saved.get_by_role("button", name="Review link")
    if width == 390:
        review.tap()
    else:
        review.press("Enter")
        expect(page.locator("#inspector")).to_contain_text("Posting reference: R-700002-1")
    sheet = page.locator("#sheet")
    expect(sheet).to_contain_text("Posting reference: R-700002-1")
    expect(sheet.get_by_role("link", name="Search NVIDIA careers (opens in a new tab)")).to_have_attribute("href", career)
    expect(sheet.get_by_role("button", name="Receipt Card")).to_have_count(0)
    expect(sheet.get_by_role("link", name="Try original link")).to_have_attribute("href", original)
    page.keyboard.press("Escape")
    expect(review).to_be_focused()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    moved = observe(2, "New_R-700002-1/apply", "Other_R-700002")
    page.reload()
    expect(saved.get_by_role("link", name="Direct Apply")).to_have_attribute("href", moved)
    refreshed = entry()
    assert refreshed["job"]["url"] == moved and refreshed["job"]["job_hash"] == key
    assert {**refreshed, "job": before["job"]} == before
    page.locator("#navTracker").click()
    for _ in range(2):
        expect(saved).to_contain_text("Saved copy")
        saved.get_by_role("button", name="Review link").click()
        expect(sheet.get_by_role("link", name="Try saved link")).to_have_attribute("href", moved)
        expect(page.locator("#jobNotes")).to_have_value("Private synthetic note")
        page.keyboard.press("Escape")
        page.reload()
    assert not any(key in req or "/api/check-url" in req or "myworkdayjobs.com" in req for req in requests)


def test_quick_filters_keep_full_company_results_and_follow_the_query(browser_app):
    page, _ = browser_app
    page.set_viewport_size({"width": 390, "height": 844})
    open_app(page)
    quick = page.get_by_role("group", name="Quick filters")
    grouped = quick.get_by_role("button", name="1 per company")
    search = page.get_by_role("textbox", name="Search openings")
    stripe = page.locator(".job-card .comp-btn").filter(has_text="Stripe")
    expect = playwright.expect
    expect(stripe).to_have_count(1)
    search.fill("Stripe")
    expect(grouped).to_have_attribute("aria-pressed", "false")
    expect(stripe).to_have_count(2)
    search.clear()
    expect(grouped).to_have_attribute("aria-pressed", "true")
    expect(stripe).to_have_count(1)
    for name in ("India", "US", "Europe", "Remote", "Fresh ≤3d"):
        chip = quick.get_by_role("button", name=name, exact=True)
        chip.click()
        expect(chip).to_have_attribute("aria-pressed", "true")
        expect(chip).to_be_focused()
        chip.click()
        expect(chip).to_have_attribute("aria-pressed", "false")
    stripe.click()
    expect(grouped).to_be_disabled()
    expect(stripe).to_have_count(2)
    assert page.evaluate("document.documentElement.scrollWidth") == 390


@pytest.mark.parametrize("browser_app,width", [("touch", 320), ("touch", 360), ("live", 1366)], indirect=["browser_app"])
def test_public_header_returns_to_local_tracker_and_saved_role_can_be_removed(browser_app, width):
    page, requests = browser_app
    page.set_viewport_size({"width": width, "height": 800})
    expect = playwright.expect

    def activate(control):
        if width < 600:
            control.tap()
        else:
            control.focus()
            control.press("Enter")

    open_app(page)
    role = page.locator(".job-card").first
    job_id = role.get_attribute("data-job")
    target = page.locator(f'.job-card[data-job="{job_id}"]')
    toggle = target.locator('[data-action="save"]')
    expect(toggle).to_have_attribute("title", "Save role")
    activate(toggle)
    expect(toggle).to_have_attribute("title", "Remove from Saved")
    activate(page.locator("#toolbox > summary"))
    activate(page.locator("header").get_by_role("link", name="Internships"))
    expect(page).to_have_url("https://ghostless.test/internships")
    tracker = page.locator("header").get_by_role("link", name="Tracker")
    expect(tracker).to_be_in_viewport(ratio=1)
    expect(page.locator('header a[href^="/auth/login"]')).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    activate(tracker)
    expect(page.get_by_role("heading", name="Your Private Tracker")).to_be_visible()
    expect(target).to_be_visible()
    page.reload()
    expect(toggle).to_have_attribute("aria-pressed", "true")
    expect(toggle).to_have_attribute("title", "Remove from Saved")
    activate(toggle)
    expect(page.locator("#main")).to_contain_text("No saved roles yet")
    page.reload()
    expect(page.locator("#main")).to_contain_text("No saved roles yet")
    expect(target).to_have_count(0)
    assert not any(job_id in url for url in requests)


@pytest.mark.parametrize("browser_app", ["touch"], indirect=True)
def test_mobile_evidence_saves_exact_role_in_place_and_returns_to_tracker(browser_app):
    page, requests = browser_app
    page.set_viewport_size({"width": 360, "height": 800})
    page.emulate_media(reduced_motion="reduce")
    open_app(page)
    expect = playwright.expect
    card = page.locator(".opening-list .job-card").nth(3)
    job_id = card.get_attribute("data-job")
    title = card.locator(".role-btn").inner_text()
    url = card.locator(".apply-link").get_attribute("href")
    evidence = card.get_by_role("button", name="Date evidence")
    evidence.evaluate("el => el.scrollIntoView({block:'center'})")
    position = page.evaluate("scrollY")
    evidence.tap()
    sheet = page.locator("#sheet")
    expect(sheet.locator("#s-title")).to_have_text(title)
    save = sheet.get_by_role("button", name="Save to Tracker")
    expect(save).to_be_in_viewport(ratio=1)
    expect(save).to_have_attribute("aria-pressed", "false")
    assert url and save.bounding_box()["height"] >= 44
    page.keyboard.press("Tab")
    expect(save).to_be_focused()
    requests.clear()
    save.tap()
    saved = sheet.get_by_role("button", name="Saved locally")
    expect(saved).to_have_attribute("aria-pressed", "true")
    expect(saved).to_have_attribute("title", "Remove from Saved")
    expect(card.locator("[data-action=save]")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#cnt-tracker")).to_have_text("1")
    assert not any("/api/" in path for path in requests)
    page.keyboard.press("Escape")
    expect(evidence).to_be_focused()
    assert page.evaluate("scrollY") == position
    page.reload()
    page.locator("#navTracker").tap()
    tracked = page.locator(f'.job-card[data-job="{job_id}"]')
    expect(tracked.locator(".role-btn")).to_have_text(title)
    tracked.get_by_role("button", name="Review link").tap()
    expect(sheet.get_by_role("link", name="Try saved link")).to_have_attribute("href", url)
    assert not any(job_id in path for path in requests)


@pytest.mark.parametrize("browser_app", ["touch"], indirect=True)
def test_mobile_evidence_keeps_notes_and_does_not_claim_a_failed_save(browser_app):
    page, _ = browser_app
    page.set_viewport_size({"width": 360, "height": 800})
    open_app(page)
    card = page.locator(".job-card").first
    job_id = card.get_attribute("data-job")
    card.locator(".role-btn").tap()
    sheet = page.locator("#sheet")
    expect = playwright.expect
    notes = sheet.locator("#jobNotes")
    notes.fill("Synthetic private note")
    expect(sheet.locator("#jobNotesStatus")).to_have_text("Note saved.")
    saved = sheet.get_by_role("button", name="Saved locally")
    saved.press("Enter")
    save = sheet.get_by_role("button", name="Save to Tracker")
    expect(save).to_be_focused()
    expect(notes).to_have_value("Synthetic private note")
    previous = page.evaluate("key => localStorage.getItem(key)", TRACKER_KEY)
    assert json.loads(previous)[job_id]["status"] == "NEW"
    page.evaluate("() => { Storage.prototype.setItem = () => { throw new DOMException('Full', 'QuotaExceededError'); }; }")
    save.tap()
    expect(page.locator("#toast")).to_contain_text("could not be saved")
    expect(save).to_have_attribute("aria-pressed", "false")
    expect(notes).to_have_value("Synthetic private note")
    assert page.evaluate("key => localStorage.getItem(key)", TRACKER_KEY) == previous


def test_mobile_evidence_cannot_replace_a_newer_applied_status(browser_app):
    page, _ = browser_app
    page.set_viewport_size({"width": 360, "height": 800})
    open_app(page)
    card = page.locator(".opening-list .job-card").first
    job_id = card.get_attribute("data-job")
    card.get_by_role("button", name="Date evidence").click()
    sheet = page.locator("#sheet")
    save = sheet.get_by_role("button", name="Save to Tracker")
    playwright.expect(save).to_be_visible()
    page.evaluate("""async hash => {
        const {S} = await import('/static/js/core.js');
        const job = S.loadedJobs.find(j => j.job_hash === hash);
        localStorage.setItem('ghostless_tracker_v3', JSON.stringify({[hash]: {job, status:'APPLIED', notes:'Keep me'}}));
    }""", job_id)
    save.press("Enter")
    playwright.expect(page.locator("#toast")).to_contain_text("status changed")
    playwright.expect(sheet.locator("#sheetSave")).to_have_count(0)
    playwright.expect(sheet.get_by_role("button", name="Close drawer")).to_be_focused()
    entry = json.loads(page.evaluate("key => localStorage.getItem(key)", TRACKER_KEY))[job_id]
    assert entry["status"] == "APPLIED" and entry["notes"] == "Keep me"


@pytest.mark.parametrize("width", [390, 1366])
def test_company_openings_reload_keeps_only_applied_filters_in_this_entry(browser_app, width):
    from jobos import live_index, seo
    from jobos.db import utc_now

    page, requests = browser_app
    page.set_viewport_size({"width": width, "height": 844})
    board = next(b for b in live_index.load_public_catalog() if b["name"] == "Okta")
    roles = [dict(title=title, location=loc, first_published_at=utc_now(),
                  url=f"https://jobs.example.test/okta/{i}") for i, (title, loc) in enumerate((
        ("Software Engineer", "Pune, India"), ("Software Engineer", "London"), ("Systems Engineer", "Pune, India"),
    ))]
    live_index._persist_batch_results([(board, roles, True)])
    seo.rebuild_seo_snapshot()
    page.goto("https://ghostless.test/companies/okta")
    page.get_by_role("link", name="Search & filter Okta").click()
    expect = playwright.expect
    expect(page.locator(".job-card")).to_have_count(3)
    entry = page.url
    page.locator('[data-quick="loc"][data-value="india"]').click()
    page.get_by_label("Search openings").fill("software engineer")
    page.locator(".search-form button[type=submit]").click()
    expect(page.locator(".job-card")).to_have_count(1)
    page.locator("#filtersPanel > summary").click()
    page.locator('[data-filter="freshness"][data-value="7d"]').click()
    page.get_by_label("Sort openings").select_option("score")
    expect(page.locator("#resultMeta")).to_have_text("1 matching role at Okta")
    assert page.url == entry
    assert page.evaluate("key => localStorage.getItem(key)", SEARCH_KEY) is None
    requests.clear()
    page.reload()
    expect(page.locator("#resultMeta")).to_have_text("1 matching role at Okta")
    expect(page.locator("#searchInput")).to_have_value("software engineer")
    expect(page.locator("#activeCriteria")).to_contain_text("India · Okta · Fresh ≤7d")
    expect(page.locator("#sortSelect")).to_have_value("score")
    calls = [dict(parse_qsl(urlsplit(u).query)) for u in requests if "/api/jobs?" in u]
    assert calls and all(c["q"] == "software engineer" and c["loc"] == "india" and c["company"] == "Okta"
                         and c["freshness"] == "7d" and c["sort"] == "score" for c in calls)
    page.goto("https://ghostless.test/")
    page.goto(entry)
    expect(page.locator(".job-card")).to_have_count(3)
    expect(page.locator("#searchInput")).to_have_value("")


def test_region_handoff_shows_roles_and_respects_grouping_override_and_reset(browser_app):
    page, _ = browser_app
    page.goto("https://ghostless.test/jobs/india")
    hub = page.evaluate("async () => (await fetch('/api/jobs/hubs/india')).json()")
    assert hub["total_open"] > hub["company_count"]
    page.get_by_role("link", name="Search & filter India").click()
    expect = playwright.expect
    grouped = page.get_by_role("button", name="1 per company")
    expect(page.locator(".job-card")).to_have_count(hub["total_open"])
    expect(grouped).to_have_attribute("aria-pressed", "false")
    grouped.click()
    expect(page.locator(".job-card")).to_have_count(hub["company_count"])
    page.reload()
    expect(grouped).to_have_attribute("aria-pressed", "true")
    expect(page.locator(".job-card")).to_have_count(hub["company_count"])
    page.locator("#searchInput").fill("missing fixture")
    page.get_by_role("button", name="Reset Filters").click()
    expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    expect(page.locator("#activeCriteria")).not_to_contain_text("India")
    page.reload()
    expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    expect(page.locator("#activeCriteria")).not_to_contain_text("India")
    expect(grouped).to_have_attribute("aria-pressed", "true")
    page.locator("#searchInput").fill("Stripe")
    expect(grouped).to_have_attribute("aria-pressed", "false")
    page.goto("https://ghostless.test/?loc=india&freshness=no_ghost")
    expect(grouped).to_have_attribute("aria-pressed", "true")


def test_reload_rejects_private_input_and_malformed_history(browser_app):
    page, requests = browser_app
    open_app(page)
    query = page.locator("#searchInput")
    for value in ("private@example.test", "private-note-marker", "www.example.test/jobs/1", "1234567890"):
        with page.expect_response("**/api/jobs?**"):
            query.fill(value)
        playwright.expect(page.locator("#main")).to_contain_text("No roles match")
        assert value not in page.evaluate("JSON.stringify([history.state, localStorage, sessionStorage])")
    page.goto("https://ghostless.test/?company=Stripe&loc=india")
    playwright.expect(page.locator("#resultMeta")).to_contain_text("at Stripe")
    page.evaluate("""() => history.replaceState({openings: {
        ...history.state.openings, q:'https://example.test/private-marker', loc:'remote', resumeText:'private-marker'
    }}, '')""")
    requests.clear()
    page.reload()
    playwright.expect(page.locator("#activeCriteria")).to_contain_text("India · Stripe")
    playwright.expect(query).to_have_value("")
    assert not any("private-marker" in url for url in requests)
    assert "private-marker" not in page.evaluate("JSON.stringify(history.state)")


def test_search_alert_closes_immediately_on_edits_and_reopens_with_current_scope(browser_app):
    page, requests = browser_app
    page.set_viewport_size({"width": 375, "height": 812})
    page.goto("https://ghostless.test/?q=software%20engineer&loc=india&freshness=7d")
    expect = playwright.expect
    toggle = page.get_by_role("button", name="Email alerts")
    form = page.locator("#searchAlert form")
    search = page.locator("#searchInput")
    toggle.click()
    expect(form).to_have_attribute("data-value", "software engineer")
    form.locator("input").fill("visitor@example.test")
    search.fill("backend")
    expect(form).to_be_hidden()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    form.evaluate("form => form.requestSubmit()")
    expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    toggle.click()
    expect(form).to_have_attribute("data-value", "backend")
    expect(form).to_have_attribute("data-loc", "india")
    page.locator("#filtersPanel > summary").click()
    page.get_by_label("Company filter").select_option("Stripe")
    expect(form).to_be_hidden()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    expect(form).to_have_attribute("data-company", "Stripe")
    expect(form.locator("strong")).to_contain_text("backend · Stripe · india")
    for value in ("https://boards.greenhouse.io/stripe/jobs/123?tracking=private-marker", "www.example.test/jobs/1"):
        search.fill(value)
        toggle.click()
        expect(form).to_be_hidden()
        assert value not in form.evaluate("form => JSON.stringify(form.dataset)")
    assert not any("/api/alerts/" in url or "private-marker" in url for url in requests)
    assert not any(text in page.evaluate("JSON.stringify(history.state)") for text in ("private-marker", "visitor@"))


@pytest.mark.parametrize("width", [390, 1280])
def test_scout_local_ranking_return_and_tracker(browser_app, width):
    page, requests = browser_app
    page.set_viewport_size({"width": width, "height": 900})
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    page.get_by_label("Required phrases").fill("engineer, hyderabad")
    page.get_by_label("Preferred phrases").fill("ledger, private-test, ledger")
    check = page.get_by_role("button", name="Save goal")
    check.click()
    expect = playwright.expect
    expect(page.locator("#scoutStatus")).to_contain_text("Last successful check")
    first = page.locator(".job-card").first
    expect(first).to_contain_text("1/2 preferred: ledger")
    expect(first).to_contain_text("Location: IN-Remote-Hyderabad")
    expect(page.locator("#main")).to_contain_text("First check for this goal")
    assert page.evaluate("document.documentElement.scrollWidth") == width
    first.get_by_role("button", name="Date evidence").click()
    expect(page.locator("#sheet")).to_be_visible()
    page.keyboard.press("Escape")
    first.locator("[data-action=save]").click()
    expect(page.locator("#cnt-tracker")).to_have_text("1")
    first.locator("summary").click()
    first.get_by_text("Hide role").click()
    expect(page.locator("#main")).not_to_contain_text("Distributed Systems Engineer, Ledger")
    page.get_by_text("Undo last tracker change").click()
    expect(first.locator("[data-action=save]")).to_have_attribute("aria-pressed", "true")
    conn = get_conn()
    conn.execute("UPDATE jobs SET title='New Engineer', location='Hyderabad' WHERE location LIKE '%Bengaluru%' AND company_name='Databricks'")
    conn.commit()
    conn.close()
    page.reload()
    page.get_by_role("button", name="Career scout").click()
    expect(page.get_by_label("Required phrases")).to_have_value("engineer, hyderabad")
    check.click()
    expect(page.locator("#main")).to_contain_text("0 newly indexed · 1 other changes")
    page.get_by_text("Changes only").click()
    expect(page.locator(".job-card")).to_have_count(1)
    expect(first).to_contain_text("New Engineer")
    expect(first).to_contain_text("0/2 preferred")
    check.click()
    expect(page.locator("#main")).to_contain_text("0 newly indexed · 0 other changes")
    page.get_by_label("Required phrases").fill("no-such-title")
    check.click()
    expect(page.locator("#main")).to_contain_text("First check for this goal")
    expect(page.locator(".job-card")).to_have_count(0)
    assert not any("private-test" in url or "no-such-title" in url for url in requests)
    assert len([url for url in requests if url.endswith("/api/scout/snapshot")]) == 4
    page.get_by_text("Forget goal and check history").click()
    expect(page.locator("#scoutStatus")).to_have_text("Your first check sets a baseline.")
    assert page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')") is None
    expect(page.locator("#cnt-tracker")).to_have_text("1")


def open_planner(page, availability="available"):
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    page.evaluate("""availability => {
        window.ai = {availability, calls: [], created: 0, destroyed: 0, output: JSON.stringify({
            required: ['engineer', 'Hyderabad'], preferred: ['remote'], excluded: ['Databricks']
        })};
        Object.defineProperty(globalThis, 'LanguageModel', {value: {
            availability: async options => { ai.availabilityOptions = options; return ai.availability; },
            create: async options => {
                const {signal} = options;
                ai.created++;
                ai.signal = signal;
                ai.createOptions = options;
                if (options.monitor) {
                    ai.monitor = new EventTarget();
                    options.monitor(ai.monitor);
                }
                if (ai.setupWait) await new Promise((resolve, reject) => {
                    ai.finishSetup = resolve;
                    ai.failSetup = name => reject(new DOMException('setup failed', name));
                    signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')));
                });
                return {
                    async *promptStreaming(input, options) {
                        ai.calls.push({input, schema: options.responseConstraint, signal: options.signal === signal});
                        if (ai.wait) await new Promise(resolve => { ai.finish = resolve; });
                        yield ai.output.slice(0, 10);
                        yield ai.output.slice(10);
                    },
                    destroy() { ai.destroyed++; }
                };
            }
        }});
    }""", availability)
    page.get_by_label("What are you looking for?").fill(
        "Private-goal: engineer in Hyderabad, prefer remote, avoid Databricks"
    )
    return page.get_by_role("button", name="Suggest criteria on device")


@pytest.mark.parametrize("width", [390, 1280])
def test_planner_review_exclusions_and_private_prep(browser_app, width):
    page, requests = browser_app
    page.set_viewport_size({"width": width, "height": 850})
    conn = get_conn()
    conn.execute("UPDATE jobs SET description_snippet='Python, C++ and Django.' WHERE title LIKE '%Ledger%'")
    conn.commit()
    conn.close()
    start = open_planner(page)
    expect = playwright.expect
    traffic = []
    page.on("request", lambda request: traffic.append((request.url, request.post_data)))
    page.get_by_label("Required phrases").fill("previous criteria")
    start.click()
    expect(page.get_by_label("Proposed required")).to_have_value("engineer, Hyderabad")
    expect(page.get_by_label("Required phrases")).to_have_value("previous criteria")
    assert page.evaluate("ai.created === 1 && ai.calls.length === 1 && ai.destroyed === 1")
    call = page.evaluate("ai.calls[0]")
    assert call["signal"] and "Private-goal" in call["input"]
    assert call["schema"]["additionalProperties"] is False
    assert call["schema"]["required"] == ["required", "preferred", "excluded"]
    assert page.evaluate("document.documentElement.scrollWidth") == width
    page.get_by_label("Proposed preferred").fill("ledger")
    page.get_by_role("button", name="Use these criteria").click()
    expect(page.get_by_label("Preferred phrases")).to_have_value("ledger")
    expect(page.get_by_label("Excluded phrases")).to_have_value("Databricks")
    assert not any("scout/snapshot" in url for url in requests)
    assert page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')") is None
    page.get_by_role("button", name="Save goal").click()
    expect(page.locator(".job-card")).to_have_count(1)
    expect(page.locator(".scout-proof")).to_contain_text("1/1 preferred: ledger")
    expect(page.locator(".scout-proof")).to_contain_text("Not found in checked fields: databricks")
    page.get_by_role("button", name="Prepare application").click()
    expect(page.locator("#sheet")).to_contain_text("Skill keywords mentioned")
    expect(page.locator("#prepDraft")).to_contain_text("Distributed Systems Engineer, Ledger")
    assert "Stripe" in page.locator("#prepDraft").input_value()
    assert page.locator("#s-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    page.get_by_label("Your skills").fill("Python, C++, Go, private-skill")
    expect(page.locator("#skillEvidence")).to_contain_text("mentioned literally: c++, python")
    expect(page.locator("#skillEvidence")).to_contain_text("Not evidenced in available text: go, private-skill")
    page.locator("#prepDraft").fill("private-draft")
    page.evaluate("() => { navigator.clipboard.writeText = async value => { window.copied = value; }; }")
    page.get_by_role("button", name="Copy draft").click()
    assert page.evaluate("window.copied") == "private-draft"
    page.keyboard.press("Escape")
    expect(page.get_by_role("button", name="Prepare application")).to_be_focused()
    expect(page.locator("#prepDraft")).to_have_count(0)
    page.get_by_role("button", name="Prepare application").click()
    expect(page.locator("#prepSkills")).to_have_value("")
    assert "private-draft" not in page.locator("#prepDraft").input_value()
    state = page.evaluate("JSON.stringify([localStorage, sessionStorage])")
    for secret in ("Private-goal", "private-skill", "private-draft"):
        assert secret not in state and secret not in str(traffic)
    assert all("ghostless.test/" in url and (not body or (
        url == "https://ghostless.test/api/events" and json.loads(body) == {"event": "scout_check"}
    )) for url, body in traffic)
    page.reload()
    page.get_by_role("button", name="Career scout").click()
    expect(page.get_by_label("Excluded phrases")).to_have_value("databricks")
    expect(page.locator("#plainGoal")).to_have_value("")
    page.get_by_label("Excluded phrases").fill("engineer")
    page.get_by_role("button", name="Save goal").click()
    expect(page.locator("#scoutStatus")).to_contain_text("conflicting")
    page.get_by_label("Excluded phrases").fill("")
    page.get_by_role("button", name="Save goal").click()
    expect(page.locator(".job-card")).to_have_count(2)
    expect(page.locator("#main")).to_contain_text("First check for this goal")


def test_planner_unavailable_and_untrusted_results_leave_manual_path(browser_app):
    page, requests = browser_app
    start = open_planner(page, "downloadable")
    expect = playwright.expect
    start.click()
    expect(page.locator("#planStatus")).to_contain_text("Nothing was downloaded")
    expect(page.locator("#aiSetup")).to_be_visible()
    assert page.evaluate("ai.created") == 0
    page.evaluate("ai.availability = 'available'")
    for count, text in enumerate([
        "not JSON", " " * 2050,
        '{"required":["engineer"],"preferred":[],"excluded":[],"extra":true}',
        '{"required":["engineer"],"preferred":["Engineer"],"excluded":[]}',
        '{"required":["invented"],"preferred":[],"excluded":[]}',
        '{"required":[1],"preferred":[],"excluded":[]}',
    ], 1):
        page.evaluate("value => { ai.output = value; }", text)
        start.click()
        expect(page.locator("#planStatus")).to_contain_text("valid on-device proposal")
        expect(page.locator("#planReview")).to_be_hidden()
        assert page.evaluate("ai.destroyed") == count
    assert not any("scout/snapshot" in url for url in requests)
    assert page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')") is None
    goal = page.locator("#plainGoal")
    goal.fill("I want a ledger role")
    goal.evaluate("el => { el.focus(); el.setSelectionRange(9, 15); }")
    page.get_by_role("button", name="+ required").click()
    expect(page.get_by_label("Required phrases")).to_have_value("ledger")
    page.get_by_role("button", name="Save goal").click()
    expect(page.locator(".job-card")).to_have_count(1)


@pytest.mark.parametrize("action", ["cancel", "edit", "navigate", "timeout"])
def test_planner_discards_late_output(browser_app, action):
    page, requests = browser_app
    start = open_planner(page)
    page.evaluate("""() => {
        ai.wait = true;
        const schedule = window.setTimeout;
        window.setTimeout = (fn, ms, ...args) => {
            if (ms === 20000) ai.expire = fn;
            return schedule(fn, ms, ...args);
        };
    }""")
    start.click()
    expect = playwright.expect
    expect(page.locator("#cancelPlan")).to_be_visible()
    assert page.evaluate("!!ai.finish")
    if action == "cancel":
        page.get_by_role("button", name="Cancel planning").click()
        expect(page.locator("#planStatus")).to_contain_text("cancelled")
    elif action == "edit":
        page.get_by_label("Excluded phrases").fill("new criteria")
    elif action == "navigate":
        page.get_by_text("Back to openings").click()
    else:
        page.evaluate("ai.expire()")
        expect(page.locator("#planStatus")).to_contain_text("timed out")
    page.evaluate("ai.finish()")
    assert page.evaluate("ai.signal.aborted && ai.destroyed === 1 && ai.calls.length === 1")
    expect(page.locator("#planReview")).to_be_hidden()
    assert page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')") is None
    assert not any("scout/snapshot" in url for url in requests)


def test_ai_setup_is_opt_in_and_never_prompts(browser_app):
    page, requests = browser_app
    start = open_planner(page, "downloadable")
    expect = playwright.expect
    setup = page.get_by_role("button", name="Set up on-device AI")
    expect(setup).to_be_hidden()
    start.click()
    expect(page.locator("#aiSetup")).to_contain_text("several gigabytes")
    expect(page.locator("#aiSetup")).to_contain_text("manually")
    assert page.evaluate("ai.created") == 0
    page.evaluate("ai.setupWait = true")
    setup.click()
    expect(page.locator("#planStatus")).to_contain_text("Setting up on-device AI")
    assert page.evaluate("!!ai.monitor")
    assert page.evaluate("ai.createOptions.expectedInputs[0].languages[0] === 'en'")
    assert page.evaluate("JSON.stringify(ai.availabilityOptions) === JSON.stringify({expectedInputs: ai.createOptions.expectedInputs, expectedOutputs: ai.createOptions.expectedOutputs})")
    page.evaluate("ai.monitor.dispatchEvent(Object.assign(new Event('downloadprogress'), {loaded: 0.42}))")
    expect(page.locator("#planStatus")).to_contain_text("42%")
    expect(page.locator("#setupProgress")).to_have_attribute("value", "0.42")
    expect(start).to_be_disabled()
    page.get_by_label("Required phrases").fill("ledger")
    expect(page.locator("#planStatus")).to_contain_text("42%")
    page.get_by_role("button", name="Save goal").click()
    expect(page.locator("#scoutStatus")).to_contain_text("setup is in progress")
    page.evaluate("ai.monitor.dispatchEvent(Object.assign(new Event('downloadprogress'), {loaded: 1}))")
    expect(page.locator("#planStatus")).to_contain_text("preparing")
    page.evaluate("ai.finishSetup()")
    expect(page.locator("#planStatus")).to_contain_text("ready")
    expect(start).to_be_focused()
    expect(page.locator("#aiSetup")).to_be_hidden()
    assert page.evaluate("ai.calls.length === 0 && ai.destroyed === 1")
    expect(page.locator("#planReview")).to_be_hidden()
    assert not any("scout/snapshot" in url for url in requests)
    page.evaluate("ai.availability = 'available'; ai.setupWait = false")
    start.click()
    expect(page.get_by_label("Proposed required")).to_have_value("engineer, Hyderabad")
    assert page.evaluate("ai.calls.length === 1 && ai.createOptions.monitor === undefined")
    expect(page.get_by_label("Required phrases")).to_have_value("ledger")


@pytest.mark.parametrize("outcome", ["cancel", "NotAllowedError", "QuotaExceededError", "navigate"])
def test_ai_setup_interruptions_leave_manual_path(browser_app, outcome):
    page, _ = browser_app
    start = open_planner(page, "downloading")
    expect = playwright.expect
    start.click()
    expect(page.locator("#planStatus")).to_contain_text("already downloading")
    page.evaluate("ai.setupWait = true")
    page.get_by_role("button", name="Set up on-device AI").click()
    expect(page.locator("#planStatus")).to_contain_text("Setting up on-device AI")
    assert page.evaluate("!!ai.monitor")
    if outcome == "cancel":
        page.get_by_role("button", name="Cancel setup").click()
        expect(page.locator("#planStatus")).to_contain_text("Setup cancelled")
        assert page.evaluate("ai.signal.aborted")
    elif outcome == "navigate":
        page.get_by_text("Back to openings").click()
        assert page.evaluate("ai.signal.aborted")
        return
    else:
        page.evaluate("name => ai.failSetup(name)", outcome)
        expect(page.locator("#planStatus")).to_contain_text("blocked" if outcome == "NotAllowedError" else "storage")
    expect(page.locator("#planStatus")).to_contain_text("manually")
    expect(page.get_by_role("button", name="Set up on-device AI")).to_be_enabled()
    expect(start).to_be_enabled()
    assert page.evaluate("ai.calls.length") == 0
    page.get_by_label("Required phrases").fill("ledger")
    page.get_by_role("button", name="Save goal").click()
    expect(page.locator(".job-card")).to_have_count(1)


@pytest.mark.parametrize("availability", ["unavailable", None])
def test_ai_unavailable_offers_no_setup(browser_app, availability):
    page, _ = browser_app
    start = open_planner(page, availability or "available")
    if availability is None:
        page.evaluate("() => { Object.defineProperty(globalThis, 'LanguageModel', {value: undefined}); }")
    start.click()
    playwright.expect(page.locator("#planStatus")).to_contain_text("unavailable")
    playwright.expect(page.locator("#aiSetup")).to_be_hidden()
    assert page.evaluate("ai.created") == 0


def test_scout_explicit_work_mode_labels_and_unclear_mentions(browser_app):
    page, _ = browser_app
    conn = get_conn()
    conn.execute("UPDATE jobs SET title='Software Engineer', location='Remote (US)' WHERE title LIKE 'Distributed Systems Engineer, Ledger%'")
    conn.execute("UPDATE jobs SET location='Remote US' WHERE company_name='Databricks' AND location='Hyderabad, India'")
    conn.execute("UPDATE jobs SET location='Remote India' WHERE company_name='Databricks' AND location LIKE 'Bengaluru%'")
    conn.execute("UPDATE jobs SET title='Remote Sensing Engineer', location='Hyderabad, India' WHERE company_name='Supabase'")
    conn.commit()
    conn.close()
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    must = page.get_by_label("Required phrases")
    avoid = page.get_by_label("Excluded phrases")
    check = page.get_by_role("button", name="Save goal")
    must.fill("engineer")
    avoid.fill("remote")
    check.click()
    expect = playwright.expect
    main = page.locator("#main")
    expect(main.locator(".scout-proof").first).to_be_visible()
    for location in ("Remote (US)", "Remote US", "Remote India", "(Remote)"):
        expect(main).not_to_contain_text(location)
    sensing = page.locator(".job-card").filter(has_text="Remote Sensing Engineer").first
    expect(sensing).to_contain_text("Unclear work-mode mention, not counted: remote (Title: Remote Sensing Engineer)")
    expect(sensing).not_to_contain_text("Not found in checked fields")
    other = page.locator(".job-card").filter(has_not_text="Remote Sensing").first
    expect(other).to_contain_text("Not found in checked fields: remote")
    avoid.fill("")
    must.fill("engineer, remote")
    check.click()
    for location in ("Location: Remote (US)", "Location: Remote US", "Location: Remote India"):
        expect(main).to_contain_text(location)
    expect(main).not_to_contain_text("Remote Sensing Engineer")


def test_copied_draft_has_no_unfilled_instructions(browser_app):
    page, _ = browser_app
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    page.get_by_label("Required phrases").fill("ledger")
    page.get_by_role("button", name="Save goal").click()
    page.get_by_role("button", name="Prepare application").click()
    page.evaluate("() => { navigator.clipboard.writeText = async value => { window.copied = value; }; }")
    page.get_by_role("button", name="Copy draft").click()
    copied = page.evaluate("window.copied")
    assert "[" not in copied and "]" not in copied and "Add a specific example" not in copied
    playwright.expect(page.locator("#sheet")).to_contain_text("true example")


def _server_ai(page, status, plan_reply=None):
    pending, bodies = [], []
    page.route("**/api/scout/plan/status", lambda route: route.fulfill(json=status))

    def reply(route):
        bodies.append(route.request.post_data)
        if plan_reply is None:
            pending.append(route)
        else:
            route.fulfill(**plan_reply)

    page.route("**/api/scout/plan", reply)
    return pending, bodies


@pytest.mark.parametrize("status", ["disabled", "failed"])
def test_server_ai_not_configured_shows_manual_only(browser_app, status):
    page, requests = browser_app
    if status == "failed":
        page.route("**/api/scout/plan/status", lambda route: route.fulfill(status=500, body="boom"))
    open_app(page)
    with page.expect_response("**/api/scout/plan/status") as response:
        page.get_by_role("button", name="Career scout").click()
    response.value.finished()
    expect = playwright.expect
    expect(page.locator("#serverAi")).to_be_hidden()
    expect(page.locator("#serverAiNote")).to_have_text("")
    expect(page.get_by_role("button", name="Suggest with server AI")).to_be_hidden()
    hero = page.locator(".hero-sub")
    expect(hero).to_have_text(
        "Check up to 1,000 recently indexed roles. Your goal and criteria stay in this browser. "
        "Ranking uses keyword rules, not AI or a hiring prediction."
    )
    visible = page.locator("body").inner_text().lower()
    assert "operator" not in visible and "server ai" not in visible
    assert "not configured" not in page.content()
    if status == "disabled":
        assert any(url.endswith("/api/scout/plan/status") for url in requests)


@pytest.mark.parametrize("width", [390, 1280])
def test_server_ai_proposal_is_explicit_reviewed_and_not_applied(browser_app, width):
    page, requests = browser_app
    page.set_viewport_size({"width": width, "height": 850})
    _, bodies = _server_ai(
        page, {"enabled": True, "host": "ai.example", "model": "test-model"},
        {"json": {"plan": {"required": ["engineer", "Hyderabad"], "preferred": ["remote"], "excluded": ["Databricks"]}}},
    )
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    expect = playwright.expect
    note = page.locator("#serverAiNote")
    expect(note).to_contain_text("ai.example, model test-model")
    expect(note).to_contain_text("not on-device")
    expect(page.locator("#serverAi")).to_be_visible()
    expect(page.locator(".hero-sub")).to_contain_text(
        "Your goal and criteria stay in this browser, unless you choose Suggest with server AI, "
        "which sends only your typed goal to ai.example."
    )
    server = page.get_by_role("button", name="Suggest with server AI")
    server.click()
    expect(page.locator("#planStatus")).to_contain_text("1–500")
    assert bodies == []
    page.get_by_label("What are you looking for?").fill(
        "Private-goal: engineer in Hyderabad, prefer remote, avoid Databricks"
    )
    server.click()
    expect(page.locator("#planReview")).to_contain_text("Server AI proposal")
    expect(page.get_by_label("Proposed required")).to_have_value("engineer, Hyderabad")
    expect(page.get_by_label("Required phrases")).to_have_value("")
    assert json.loads(bodies[0]) == {"goal": "Private-goal: engineer in Hyderabad, prefer remote, avoid Databricks"}
    assert not any("scout/snapshot" in url for url in requests)
    assert page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')") is None
    assert page.evaluate("document.documentElement.scrollWidth") == width
    page.get_by_role("button", name="Use these criteria").click()
    expect(page.get_by_label("Excluded phrases")).to_have_value("Databricks")
    assert not any("scout/snapshot" in url for url in requests)


@pytest.mark.parametrize(("reply", "message"), [
    ({"json": {"plan": {"required": ["invented"], "preferred": [], "excluded": []}}}, "valid proposal"),
    ({"json": {"plan": {"required": ["engineer"], "preferred": [], "excluded": [], "extra": []}}}, "valid proposal"),
    ({"status": 429, "json": {"detail": "Too many planning requests. Wait a minute or enter phrases manually."}}, "Too many"),
    ({"status": 502, "body": "<html>bad gateway</html>"}, "could not produce a proposal"),
])
def test_server_ai_invalid_or_failed_replies_leave_manual_path(browser_app, reply, message):
    page, _ = browser_app
    _server_ai(page, {"enabled": True, "host": "ai.example", "model": "m"}, reply)
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    page.get_by_label("What are you looking for?").fill("engineer role")
    page.get_by_role("button", name="Suggest with server AI").click()
    expect = playwright.expect
    expect(page.locator("#planStatus")).to_contain_text(message)
    expect(page.locator("#planStatus")).to_contain_text("manually")
    expect(page.locator("#planReview")).to_be_hidden()
    expect(page.get_by_role("button", name="Suggest with server AI")).to_be_enabled()


@pytest.mark.parametrize("action", ["cancel", "edit"])
def test_server_ai_late_reply_is_discarded(browser_app, action):
    page, _ = browser_app
    pending, _ = _server_ai(page, {"enabled": True, "host": "ai.example", "model": "m"})
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    goal = page.get_by_label("What are you looking for?")
    goal.fill("engineer in Hyderabad")
    page.get_by_role("button", name="Suggest with server AI").click()
    expect = playwright.expect
    expect(page.locator("#cancelPlan")).to_be_visible()
    if action == "cancel":
        page.get_by_role("button", name="Cancel planning").click()
        expect(page.locator("#planStatus")).to_contain_text("cancelled")
    else:
        goal.fill("something else")
    for route in pending:
        try:
            route.fulfill(json={"plan": {"required": ["engineer"], "preferred": [], "excluded": []}})
        except Exception:
            pass  # Aborted by the page, as intended.
    page.wait_for_timeout(200)
    expect(page.locator("#planReview")).to_be_hidden()
    expect(page.get_by_label("Required phrases")).to_have_value("")


def test_scout_rss_link_uses_checked_criteria(browser_app):
    page, _ = browser_app
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    page.get_by_label("Required phrases").fill("engineer, hyderabad")
    page.get_by_label("Excluded phrases").fill("databricks")
    page.get_by_role("button", name="Save goal").click()
    expect = playwright.expect
    expect(page.locator(".scout-proof").first).to_be_visible()
    page.evaluate("() => { navigator.clipboard.writeText = async value => { window.copied = value; }; }")
    page.get_by_role("button", name="Copy RSS link for these criteria").click()
    expect(page.locator("#toast")).to_have_text("Scout RSS link copied")
    link = page.evaluate("window.copied")
    assert link.startswith(page.evaluate("location.origin") + "/api/scout/feed.xml?")
    assert "required=engineer%2Chyderabad" in link and "excluded=databricks" in link
    xml = page.evaluate("url => fetch(url).then(r => r.text())", link)
    titles = [i.findtext("title") for i in ET.fromstring(xml).findall("./channel/item")]
    cards = page.locator(".job-card .role-btn").all_inner_texts()
    assert sorted(t.split(": ", 1)[1] for t in titles) == sorted(cards)


def test_scout_rss_link_fits_server_limit_for_longest_accepted_goal(browser_app):
    page, _ = browser_app
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    expect = playwright.expect
    expect(page.locator(".hero-sub")).to_contain_text("Your goal and criteria stay in this browser.")
    letters = "abcdefghijklmnopqrstuvwxyz"
    compact = ",".join([a + b for a in letters for b in letters][:53])
    assert len(compact) == 158
    page.get_by_label("Required phrases").fill("engineer\x01")
    page.get_by_role("button", name="Save goal").click()
    expect(page.locator("#scoutStatus")).to_contain_text("Remove control characters")
    assert page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')") is None
    page.get_by_label("Required phrases").fill("engineer")
    page.get_by_label("Preferred phrases").fill(compact)
    page.get_by_role("button", name="Save goal").click()
    expect(page.locator(".scout-proof").first).to_be_visible()
    page.evaluate("() => { navigator.clipboard.writeText = async value => { window.copied = value; }; }")
    page.get_by_role("button", name="Copy RSS link for these criteria").click()
    expect(page.locator("#toast")).to_have_text("Scout RSS link copied")
    link = page.evaluate("window.copied")
    params = dict(parse_qsl(urlsplit(link).query))
    assert params["preferred"] == compact and all(len(v) <= 160 for v in params.values())
    status, xml = page.evaluate("url => fetch(url).then(async r => [r.status, await r.text()])", link)
    assert status == 200
    items = ET.fromstring(xml).findall("./channel/item")
    assert len(items) == min(25, page.evaluate("async () => (await import('/static/js/career-scout.js')).scoutRun.matches.length"))


def test_ui_plan_grounding_matches_server_token_rule(browser_app):
    page, _ = browser_app
    open_app(page)
    cases = [
        ("Django developer", "go"), ("Go and Django", "go"), ("Senior C++ engineer", "C++"),
        ("Senior C++ engineer", "c"), ("C# on .NET", "C#"), ("C# on .NET", ".NET"), ("Node.js backend", "Node.js"),
        ("machine learning engineer", "machine learning"), ("engineers wanted", "engineer"),
        ("rust_lang team", "rust"), ("über-cool Zürich", "zürich"), ("Gö in Göttingen", "gö"),
    ]
    browser = page.evaluate("""async cases => {
        const {phraseGrounded} = await import('/static/js/career-scout.js');
        return cases.map(([goal, phrase]) => phraseGrounded(goal, phrase));
    }""", cases)
    assert browser == [scout.phrase_grounded(goal, phrase) for goal, phrase in cases]
    assert browser[:4] == [False, True, True, False]
    plan = json.dumps({"required": ["go"], "preferred": [], "excluded": []})
    assert page.evaluate("""async ([plan, goal]) => {
        const {validatePlan} = await import('/static/js/career-scout.js');
        try { validatePlan(plan, goal); return true; } catch { return false; }
    }""",
                         [plan, "Django developer"]) is False


def test_scout_failed_source_recovery_is_not_new(browser_app):
    page, _ = browser_app
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    page.get_by_label("Required phrases").fill("ledger")
    check = page.get_by_role("button", name="Save goal")
    check.click()
    expect = playwright.expect
    expect(page.locator(".role-btn")).to_have_text("Distributed Systems Engineer, Ledger")
    conn = get_conn()
    conn.execute("UPDATE companies SET health_ok=0 WHERE name='Stripe'")
    conn.commit()
    check.click()
    expect(page.locator("#main")).to_contain_text("0 visible matches")
    conn.execute("UPDATE companies SET health_ok=1 WHERE name='Stripe'")
    conn.commit()
    conn.close()
    check.click()
    expect(page.locator("#main")).to_contain_text("1 visible matches · 0 newly indexed · 0 other changes")


def test_scout_failures_keep_last_success(browser_app):
    page, _ = browser_app
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    page.get_by_label("Required phrases").fill("engineer")
    check = page.get_by_role("button", name="Save goal")
    check.click()
    expect = playwright.expect
    expect(page.locator("#scoutStatus")).to_contain_text("Last successful check")
    before = page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')")
    page.get_by_label("Preferred phrases").fill("changed")
    pattern = "**/api/scout/snapshot"
    page.route(pattern, lambda route: route.fulfill(status=503))
    check.click()
    expect(page.locator("#scoutStatus")).to_contain_text("not advanced")
    assert page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')") == before
    page.unroute(pattern)
    conn = get_conn()
    conn.execute("UPDATE companies SET health_ok=0")
    conn.commit()
    check.click()
    expect(page.locator("#scoutStatus")).to_contain_text("not advanced")
    assert page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')") == before
    conn.execute("UPDATE companies SET health_ok=1 WHERE name='Stripe'")
    conn.commit()
    conn.close()
    page.evaluate("() => { Storage.prototype.setItem = () => { throw new Error('quota') } }")
    check.click()
    expect(page.locator("#scoutStatus")).to_contain_text("could not be saved")
    expect(page.locator(".job-card")).to_have_count(0)
    assert page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')") == before


def test_scout_rejects_truncated_snapshot(browser_app):
    page, _ = browser_app
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    page.get_by_label("Required phrases").fill("analyst")
    check = page.get_by_role("button", name="Save goal")
    calls = []

    def serve(route):
        calls.append(route.request.url)
        items = [
            dict(job_hash=str(i), title="Analyst" if i == 999 else "Other",
                 company_name="Fixture", url="https://example.org/listing", scout_source_verified=True)
            for i in range(1000)
        ]
        if len(calls) == 2:
            items.pop()
        route.fulfill(json=dict(observed_at="2026-10-16T00:00:00Z", total=1100, items=items))

    page.route("**/api/scout/snapshot", serve)
    check.click()
    expect = playwright.expect
    expect(page.locator("#main")).to_contain_text("Reviewed 1000 of 1100")
    expect(page.locator(".role-btn")).to_have_text("Analyst")
    before = page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')")
    assert json.loads(before)["ids"] == ["999"]
    check.click()
    expect(page.locator("#scoutStatus")).to_contain_text("not advanced")
    assert page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')") == before
    assert len(calls) == 2


def test_scout_edits_clear_proof_and_cancel_pending_check(browser_app):
    page, _ = browser_app
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    must = page.get_by_label("Required phrases")
    must.fill("ledger")
    check = page.get_by_role("button", name="Save goal")
    check.click()
    expect = playwright.expect
    expect(page.locator("#main")).to_contain_text("All required matched")
    saved = page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')")
    must.fill(" , ,")
    expect(page.locator(".scout-proof")).to_have_count(0)
    check.click()
    expect(page.locator("#scoutStatus")).to_contain_text("Enter at least one")

    pending = []
    snapshot = page.evaluate("fetch('/api/scout/snapshot').then(r => r.json())")
    page.route("**/api/scout/snapshot", lambda route: pending.append(route))
    must.fill("ledger")
    check.click()
    expect(page.locator("#scoutStatus")).to_contain_text("Checking")
    page.get_by_label("Preferred phrases").fill("remote")
    expect(page.locator("#scoutStatus")).to_contain_text("Goal edited")
    pending[0].fulfill(json=snapshot)
    page.evaluate("async () => (await import('/static/js/results.js')).renderMain()")
    expect(page.locator(".scout-proof")).to_have_count(0)
    assert page.evaluate(f"localStorage.getItem('{SCOUT_KEY}')") == saved


def test_scout_stale_tab_cannot_forget_or_publish_pending_result(browser_app):
    first, _ = browser_app
    open_app(first)
    first.get_by_role("button", name="Career scout").click()
    first.get_by_label("Required phrases").fill("ledger")
    first.get_by_role("button", name="Save goal").click()
    expect = playwright.expect
    expect(first.locator(".scout-proof")).to_have_count(1)

    second = first.context.new_page()
    open_app(second)
    second.get_by_role("button", name="Career scout").click()
    snapshot = second.evaluate("fetch('/api/scout/snapshot').then(r => r.json())")
    pending = []
    second.route("**/api/scout/snapshot", lambda route: pending.append(route))
    second.get_by_role("button", name="Save goal").click()
    expect(second.locator("#scoutStatus")).to_contain_text("Checking")

    first.get_by_label("Required phrases").fill("hyderabad")
    first.get_by_role("button", name="Save goal").click()
    expect(first.locator("#scoutStatus")).to_contain_text("Last successful check")
    saved = first.evaluate(f"localStorage.getItem('{SCOUT_KEY}')")
    assert json.loads(saved)["required"] == "hyderabad"
    expect(second.locator("#scoutStatus")).to_contain_text("changed in another tab")
    pending[0].fulfill(json=snapshot)
    second.get_by_text("Forget goal and check history").click()
    expect(second.locator("#scoutStatus")).to_contain_text("Reopen Scout")
    expect(second.locator(".scout-proof")).to_have_count(0)
    assert second.evaluate(f"localStorage.getItem('{SCOUT_KEY}')") == saved
    second.get_by_text("Back to openings").click()
    second.get_by_role("button", name="Career scout").click()
    expect(second.get_by_label("Required phrases")).to_have_value("hyderabad")


def test_scout_labels_reentry_separately_from_newly_indexed(browser_app):
    page, _ = browser_app
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    page.get_by_label("Required phrases").fill("engineer")
    check = page.get_by_role("button", name="Save goal")
    old = dict(job_hash="old", title="Old Engineer", company_name="Test", url="https://example.org/old",
               scout_source_verified=True, scout_first_seen_at="2024-01-01T00:00:00Z")
    new = {**old, "job_hash": "new", "title": "New Engineer", "scout_first_seen_at": "2024-04-02T00:00:00Z"}
    snapshots = iter([
        ("2024-02-01T00:00:00Z", [old]),
        ("2024-03-01T00:00:00Z", [{**old, "job_hash": "different", "title": "Other"}]),
        ("2024-05-01T00:00:00Z", [new, old]),
    ])

    def serve(route):
        observed, items = next(snapshots)
        route.fulfill(json=dict(observed_at=observed, total=len(items), items=items))

    page.route("**/api/scout/snapshot", serve)
    expect = playwright.expect
    check.click()
    expect(page.locator("#main")).to_contain_text("First check")
    check.click()
    expect(page.locator("#main")).to_contain_text("0 visible matches")
    check.click()
    expect(page.locator("#main")).to_contain_text("1 newly indexed · 1 other changes")
    expect(page.locator(".job-card").filter(has_text="Old Engineer")).to_contain_text("Not in last matching window")
    expect(page.locator(".job-card").filter(has_text="New Engineer")).to_contain_text("Newly indexed")


def test_tracker_tabs_merge_fields_and_reject_stale_status_note_and_undo(browser_app):
    first, _ = browser_app
    second = first.context.new_page()
    expect = playwright.expect
    open_app(first)
    first.get_by_role("button", name="Career scout").click()
    first.get_by_label("Required phrases").fill("engineer, hyderabad")
    first.get_by_role("button", name="Save goal").click()
    expect(first.locator(".scout-proof")).to_have_count(2)
    one, two = first.locator(".job-card").evaluate_all("cards => cards.map(c => c.dataset.job)")
    open_app(second)
    # Apply the filter before the pending keyword debounce can fire, even on a slow runner.
    second.clock.install()
    second.clock.pause_at(second.evaluate("Date.now() + 1000"))
    second.get_by_role("textbox", name="Search openings").fill("engineer hyderabad")
    second.locator("#filtersPanel > summary").click()
    second.get_by_role("button", name="All Ages").click()
    second.locator("#filtersPanel > summary").click()
    expect(second.locator("#resultMeta")).to_have_text("2 matching roles")
    for tab in (first, second):
        tab.locator(f'[data-job="{one}"]').get_by_role("button", name="Date evidence").click()
    first.locator("#jobNotes").fill("First tab note")
    expect(first.locator("#jobNotesStatus")).to_have_text("Note saved.")
    expect(second.locator("#cnt-tracker")).to_have_text("1")
    second.locator("#jobNotes").fill("Stale draft")
    expect(second.locator("#jobNotesStatus")).to_contain_text("draft was not saved")
    for tab in (first, second):
        tab.keyboard.press("Escape")
    second.clock.fast_forward(1000)
    second.clock.resume()

    def hide(tab, job_id):
        card = tab.locator(f'[data-job="{job_id}"]')
        card.locator("summary").click()
        card.get_by_text("Hide role").click()

    # The first note implicitly saved the role. Storage synced, but this card still shows NEW.
    second_save = second.locator(f'[data-job="{one}"] [data-action=save]')
    expect(second_save).to_have_attribute("aria-pressed", "false")
    second.locator(f'[data-job="{one}"] [title="Hide role"]').evaluate("button => button.click()")
    expect(second.locator("#toast")).to_contain_text("status changed in another tab")
    expect(second_save).to_have_attribute("aria-pressed", "true")
    hide(second, one)
    expect(second.locator(f'[data-job="{one}"]')).to_have_count(0)
    second_save = second.locator(f'[data-job="{two}"] [data-action=save]')
    expect(second_save).to_have_attribute("aria-pressed", "false")
    save = first.locator(f'[data-job="{two}"] [data-action=save]')
    save.click()
    expect(save).to_have_attribute("aria-pressed", "true")
    hide(second, two)
    expect(second.locator("#toast")).to_contain_text("status changed in another tab")
    expect(second_save).to_have_attribute("aria-pressed", "true")
    hide(second, two)
    expect(second.locator(f'[data-job="{two}"]')).to_have_count(0)
    first.get_by_text("Undo last tracker change").click()
    expect(first.locator("#toast")).to_contain_text("status changed in another tab")
    entries = json.loads(first.evaluate(f"localStorage.getItem('{TRACKER_KEY}')"))
    assert len(entries) == 2
    assert all(entry["status"] == "SKIPPED" for entry in entries.values())
    assert any(entry.get("notes") == "First tab note" for entry in entries.values())


def test_scout_refreshes_external_hide_without_losing_note_draft(browser_app):
    scout, _ = browser_app
    other = scout.context.new_page()
    open_app(scout)
    scout.get_by_role("button", name="Career scout").click()
    scout.get_by_label("Required phrases").fill("ledger")
    check = scout.get_by_role("button", name="Save goal")
    check.click()
    expect = playwright.expect
    expect(scout.locator(".job-card")).to_have_count(1)
    job_id = scout.locator(".job-card").get_attribute("data-job")
    scout.get_by_role("button", name="Date evidence").click()
    # The Ledger role is not Stripe's first listing in the grouped browse view.
    other.goto("https://ghostless.test/?company=Stripe")
    card = other.locator(f'[data-job="{job_id}"]')
    card.get_by_role("button", name="Date evidence").click()
    other.locator("#jobNotes").fill("Saved in other tab")
    expect(other.locator("#jobNotesStatus")).to_have_text("Note saved.")
    other.keyboard.press("Escape")
    scout.locator("#jobNotes").fill("Unsaved draft")
    expect(scout.locator("#jobNotesStatus")).to_contain_text("draft was not saved")
    # Refresh the other card after its note implicitly saved the role.
    other.reload()
    card.locator("summary").click()
    card.get_by_text("Hide role").click()
    expect(scout.locator("#main")).to_contain_text("0 visible matches")
    expect(scout.locator("#jobNotes")).to_have_value("Unsaved draft")
    scout.keyboard.press("Escape")
    check.click()
    expect(scout.locator("#main")).to_contain_text("0 visible matches · 0 newly indexed")
    expect(scout.locator(".job-card")).to_have_count(0)


def test_scout_resave_updates_listing_without_replacing_note(browser_app):
    page, _ = browser_app
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    page.get_by_label("Required phrases").fill("ledger")
    check = page.get_by_role("button", name="Save goal")
    check.click()
    expect = playwright.expect
    save = page.locator("[data-action=save]")
    save.click()
    expect(save).to_have_attribute("aria-pressed", "true")
    page.get_by_role("button", name="Date evidence").click()
    page.locator("#jobNotes").fill("Keep this note")
    expect(page.locator("#jobNotesStatus")).to_have_text("Note saved.")
    page.keyboard.press("Escape")
    save.click()
    expect(save).to_have_attribute("aria-pressed", "false")
    job_id = page.locator(".job-card").get_attribute("data-job")

    def entry():
        return json.loads(page.evaluate(f"localStorage.getItem('{TRACKER_KEY}')"))[job_id]

    before = entry()
    conn = get_conn()
    conn.execute("UPDATE jobs SET location='Berlin', updated_at='2025-02-03T00:00:00Z' WHERE job_hash=?", (job_id,))
    conn.commit()
    conn.close()
    check.click()
    expect(page.locator(".job-card")).to_contain_text("Berlin")
    save.click()
    expect(save).to_have_attribute("aria-pressed", "true")
    after = entry()
    assert after["job"]["location"] == "Berlin"
    assert after["job"]["updated_at"] == "2025-02-03T00:00:00Z"
    assert after["notes"] == "Keep this note" and after["noteVersion"] == before["noteVersion"]
    assert after["statusVersion"] != before["statusVersion"]
    page.locator("[data-view=tracker]").click()
    expect(page.locator(".job-card")).to_contain_text("Berlin")


def test_missing_web_locks_keeps_browser_data_and_search_usable(browser_app):
    page, _ = browser_app
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    page.get_by_label("Required phrases").fill("ledger")
    check = page.get_by_role("button", name="Save goal")
    check.click()
    save = page.locator("[data-action=save]")
    save.click()
    expect = playwright.expect
    expect(save).to_have_attribute("aria-pressed", "true")
    state = f"() => [localStorage.getItem('{SCOUT_KEY}'), localStorage.getItem('{TRACKER_KEY}')]"
    before = page.evaluate(state)
    page.evaluate("() => { Object.defineProperty(navigator, 'locks', {value: undefined}); }")
    save.click()
    expect(page.locator("#toast")).to_contain_text("Web Locks")
    page.get_by_role("button", name="Date evidence").click()
    page.locator("#jobNotes").fill("Not saved")
    expect(page.locator("#jobNotesStatus")).to_contain_text("Web Locks")
    page.keyboard.press("Escape")
    page.locator("#forgetScout").click()
    expect(page.locator("#scoutStatus")).to_contain_text("Web Locks")
    page.get_by_label("Required phrases").fill("different")
    check.click()
    expect(page.locator("#scoutStatus")).to_contain_text("Web Locks")
    assert page.evaluate(state) == before
    page.get_by_text("Back to openings").click()
    page.get_by_role("textbox", name="Search openings").fill("ledger")
    expect(page.locator("#resultMeta")).to_contain_text("1 matching role")
    expect(page.locator(".role-btn")).to_contain_text("Ledger")


def test_scout_uses_explicit_text_not_legacy_work_mode(browser_app):
    page, _ = browser_app
    conn = get_conn()
    conn.execute(
        "UPDATE jobs SET title='Distributed Systems Engineer', location='London', work_mode='Remote' "
        "WHERE title LIKE 'Distributed Systems Engineer, Ledger%'"
    )
    conn.execute("UPDATE jobs SET work_mode='On-site' WHERE location='Hyderabad, India'")
    conn.execute(
        "UPDATE jobs SET title='Engineer (Non-Remote)', location='Paris', work_mode='Remote' "
        "WHERE company_name='Databricks' AND location LIKE 'Bengaluru%'"
    )
    conn.execute(
        "UPDATE jobs SET title='Explicit Engineer', location='Remote', work_mode='On-site' "
        "WHERE company_name='Databricks' AND location='Hyderabad, India'"
    )
    conn.commit()
    conn.close()
    open_app(page)
    page.get_by_role("button", name="Career scout").click()
    must = page.get_by_label("Required phrases")
    must.fill("engineer, remote")
    check = page.get_by_role("button", name="Save goal")
    check.click()
    expect = playwright.expect
    expect(page.get_by_text("Location: Remote", exact=False).first).to_be_visible()
    expect(page.get_by_role("button", name="Distributed Systems Engineer", exact=True)).to_have_count(0)
    expect(page.locator("#main")).not_to_contain_text("Non-Remote")
    must.fill("engineer, london")
    page.get_by_label("Preferred phrases").fill("remote, on-site")
    check.click()
    inferred = page.locator(".job-card").filter(has_text="Distributed Systems Engineer")
    expect(inferred).to_contain_text("0/2 preferred")
    inferred.get_by_role("button", name="Date evidence").click()
    expect(page.locator("#sheet")).to_contain_text("Work mode unverified")
    page.keyboard.press("Escape")
    page.evaluate("""async key => {
        const {S} = await import('/static/js/core.js');
        const job = {...S.loadedJobs.find(j => j.title === 'Distributed Systems Engineer'), work_mode: 'Remote'};
        localStorage.setItem(key, JSON.stringify({[job.job_hash]: {status: 'SAVED', job}}));
    }""", TRACKER_KEY)
    page.reload()
    page.locator("[data-view=tracker]").click()
    expect(inferred).to_be_visible()
    expect(inferred).not_to_contain_text("Remote")
    inferred.get_by_role("button", name="Date evidence").click()
    expect(page.locator("#sheet")).to_contain_text("Work mode unverified")


@pytest.mark.parametrize("width", [390, 1280])
def test_save_reload_restore_current_results_and_remove(browser_app, width):
    page, requests = browser_app
    page.set_viewport_size({"width": width, "height": 900})
    open_app(page)
    select_hyderabad(page)
    page.locator("#main").get_by_role("button", name="Save", exact=True).click()
    playwright.expect(page.locator("#cnt-tracker")).to_have_text("1")
    tracker = page.evaluate(f"localStorage.getItem('{TRACKER_KEY}')")
    page.get_by_role("button", name="Save this search", exact=True).click()
    playwright.expect(page.locator("#savedSearchStatus")).to_have_text("Search saved on this browser.")
    page.get_by_role("button", name="Save this search", exact=True).click()
    playwright.expect(page.locator("#savedSearchStatus")).to_contain_text("already saved")
    saved = page.evaluate(f"JSON.parse(localStorage.getItem('{SEARCH_KEY}'))")
    assert len(saved["items"]) == 1
    assert saved["items"][0]["filters"] == {
        "q": "Hyderabad", "loc": "india", "company": "Databricks",
        "freshness": "fresh_72h", "one_per_company": False, "sort": "score",
    }

    conn = get_conn()
    conn.execute(
        "UPDATE jobs SET title = ? WHERE company_name = ? AND location = ?",
        ("Newly updated Hyderabad role", "Databricks", "Hyderabad, India"),
    )
    conn.commit()
    conn.close()
    page.reload()
    playwright.expect(page.locator(".restore-search")).to_have_count(1)
    page.get_by_role("textbox", name="Search openings").fill("unrelated pending query")
    page.locator(".restore-search").click()
    playwright.expect(page.get_by_role("textbox", name="Search openings")).to_have_value("Hyderabad")
    playwright.expect(page.get_by_label("Company filter")).to_have_value("Databricks")
    playwright.expect(page.get_by_label("Sort openings")).to_have_value("score")
    playwright.expect(page.locator("#main")).to_contain_text("Newly updated Hyderabad role")
    playwright.expect(page.locator("#resultMeta")).to_contain_text("1 matching role")
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.page") == 1
    playwright.expect(page.locator("#savedSearchStatus")).to_have_text("Search restored.")
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.loc") == "india"
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.freshness") == "fresh_72h"
    playwright.expect(page.get_by_role("button", name="1 per company")).to_be_disabled()
    assert any("q=Hyderabad" in url and "one_per_company=false" in url and "page=1" in url for url in requests)
    for selector in (".restore-search", ".saved-search-row button:last-child"):
        bounds = page.locator(selector).bounding_box()
        assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= width
        assert bounds["height"] >= 44

    page.locator(".saved-search-row").get_by_role("button", name="Remove", exact=False).click()
    playwright.expect(page.locator("#savedSearchStatus")).to_have_text("Saved search removed.")
    assert page.evaluate(f"localStorage.getItem('{TRACKER_KEY}')") == tracker
    page.reload()
    playwright.expect(page.locator("#savedSearches")).to_contain_text("No saved searches yet")
    playwright.expect(page.locator("#cnt-tracker")).to_have_text("1")
    page.get_by_role("link", name="Tracker", exact=True).click()
    playwright.expect(page.locator("#main")).to_contain_text("AI Inference Platform")


def test_storage_failures_do_not_claim_success_or_erase_data(browser_app):
    page, _ = browser_app
    open_app(page)
    page.get_by_role("button", name="Save this search", exact=True).click()
    original = page.evaluate(f"localStorage.getItem('{SEARCH_KEY}')")
    page.evaluate("""() => {
        Storage.prototype.setItem = () => { throw new DOMException('Full', 'QuotaExceededError'); };
    }""")
    page.get_by_role("textbox", name="Search openings").fill("Hyderabad")
    page.get_by_role("button", name="Save this search", exact=True).click()
    playwright.expect(page.locator("#savedSearches [role=alert]")).to_contain_text("could not be saved")
    assert page.evaluate(f"localStorage.getItem('{SEARCH_KEY}')") == original
    page.locator(".saved-search-row").get_by_role("button", name="Remove", exact=False).click()
    playwright.expect(page.locator(".restore-search")).to_have_count(1)
    assert page.evaluate(f"localStorage.getItem('{SEARCH_KEY}')") == original
    page.reload()
    page.evaluate(f"localStorage.setItem('{SEARCH_KEY}', '{{broken')")
    page.reload()
    playwright.expect(page.locator("#savedSearches [role=alert]")).to_contain_text("could not be read")
    page.get_by_role("button", name="Save this search", exact=True).click()
    assert page.evaluate(f"localStorage.getItem('{SEARCH_KEY}')") == "{broken"


def test_blocked_storage_still_allows_job_search(browser_app):
    page, _ = browser_app
    page.add_init_script("""Storage.prototype.getItem = () => {
        throw new DOMException('Blocked', 'SecurityError');
    };""")
    open_app(page)
    playwright.expect(page.locator("#savedSearches [role=alert]")).to_contain_text("could not be read")
    select_hyderabad(page)
    playwright.expect(page.locator("#main")).to_contain_text("AI Inference Platform")


def test_restored_search_empty_error_retry_and_missing_company(browser_app):
    page, _ = browser_app
    open_app(page)
    filters = {
        "q": "No such role", "loc": "remote", "company": "No longer indexed",
        "freshness": "", "one_per_company": False, "sort": "match",
    }
    data = {"version": 1, "items": [{"id": "missing-company", "filters": filters}]}
    page.evaluate("([key, value]) => localStorage.setItem(key, value)", [SEARCH_KEY, json.dumps(data)])
    page.reload()
    page.locator(".restore-search").click()
    playwright.expect(page.get_by_label("Company filter")).to_have_value("No longer indexed")
    playwright.expect(page.locator("#main")).to_contain_text("No roles match")
    page.route("**/api/jobs?**", lambda route: route.fulfill(status=503, json={"detail": "Unavailable"}))
    page.locator(".restore-search").click()
    playwright.expect(page.locator("#main [role=alert]")).to_contain_text("Could not load current jobs")
    page.unroute("**/api/jobs?**")
    page.get_by_role("button", name="Retry jobs").click()
    playwright.expect(page.locator("#main")).to_contain_text("No roles match")
    assert page.evaluate("async () => (await import('/static/js/storage.js')).searchFilters()") == filters


def test_restoring_search_ignores_outdated_response(browser_app):
    page, _ = browser_app
    open_app(page)
    select_hyderabad(page)
    page.get_by_role("button", name="Save this search", exact=True).click()
    delayed = []
    page.route("**/api/jobs?**", lambda route: delayed.append(route) if "q=outdated" in route.request.url else route.fallback())
    page.get_by_role("textbox", name="Search openings").fill("outdated")
    with page.expect_request("**/api/jobs?q=outdated&**"):
        page.evaluate("""async () => {
            clearTimeout((await import('/static/js/search-ui.js')).debounceTimer);
            window.pendingRender = (await import('/static/js/results.js')).renderMain();
        }""")
    page.locator(".restore-search").click()
    playwright.expect(page.locator("#resultMeta")).to_contain_text("1 matching role")
    assert len(delayed) == 1
    delayed[0].fulfill(json={"items": [], "total": 0, "page_size": 40})
    page.evaluate("window.pendingRender")
    playwright.expect(page.locator("#resultMeta")).to_contain_text("1 matching role")
    playwright.expect(page.locator("#main")).to_contain_text("AI Inference Platform")


@pytest.mark.parametrize("data", [
    {"version": 2, "items": []},
    {"version": 1, "items": [{"id": "bad", "filters": {"q": "Hyderabad"}}]},
])
def test_invalid_saved_search_schema_is_preserved(browser_app, data):
    page, _ = browser_app
    open_app(page)
    raw = json.dumps(data)
    page.evaluate("([key, value]) => localStorage.setItem(key, value)", [SEARCH_KEY, raw])
    page.reload()
    playwright.expect(page.locator("#savedSearches [role=alert]")).to_contain_text("could not be read")
    page.get_by_role("button", name="Save this search", exact=True).click()
    assert page.evaluate(f"localStorage.getItem('{SEARCH_KEY}')") == raw


def prepare_day_one_listings():
    conn = get_conn()
    conn.execute(
        "UPDATE jobs SET url = ?, salary_text = ? WHERE company_name = ? AND location = ?",
        ("https://boards.greenhouse.io/databricks/jobs/day-one-101", "INR 2,000,000 - 3,000,000",
         "Databricks", "Hyderabad, India"),
    )
    conn.execute(
        "UPDATE jobs SET url = ?, salary_text = '' WHERE company_name = ? AND location = ?",
        ("https://boards.greenhouse.io/stripe/jobs/day-one-102", "Stripe", "IN-Remote-Hyderabad"),
    )
    conn.execute("UPDATE companies SET comp_band = 'UNVERIFIED COMPANY ESTIMATE'")
    conn.execute(
        "UPDATE jobs SET title = 'Backend Engineer, Archives', location = 'Hyderabad, India', region = 'India', "
        "url = 'https://boards.greenhouse.io/confluent/jobs/day-one-older', salary_text = '' "
        "WHERE freshness_tier = 'GHOST'"
    )
    conn.commit()
    conn.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_clean_visitor_role_city_evidence_apply_and_save(browser_app, width):
    page, requests = browser_app
    prepare_day_one_listings()
    page.set_viewport_size({"width": width, "height": 900})
    open_app(page)
    playwright.expect(page.locator("#heroStrip")).to_contain_text("without a login or resume")
    page.get_by_role("button", name="Try engineer Hyderabad").click()
    playwright.expect(page.locator("#main .card")).to_have_count(2)
    assert page.locator("#main .card").first.bounding_box()["y"] < 900
    playwright.expect(page.locator("#main")).not_to_contain_text("Distributed Storage")
    playwright.expect(page.locator("#main .score-badge")).to_have_count(0)
    playwright.expect(page.locator("#main")).not_to_contain_text("UNVERIFIED COMPANY ESTIMATE")
    playwright.expect(page.locator("#main")).to_contain_text("Posted salary: INR 2,000,000 - 3,000,000")
    playwright.expect(page.locator("#main .results-note")).to_contain_text("Confirm availability with employers")
    playwright.expect(page.locator(".job-card .availability-note")).to_have_count(0)
    card = page.locator("#main .card").filter(has_text="AI Inference Platform")
    card.get_by_role("button", name="Date evidence").click()
    playwright.expect(page.locator("#s-body")).to_contain_text("Age signal: 2 day(s) from an ATS date.")
    playwright.expect(page.locator("#s-body")).to_contain_text("not reposts")
    playwright.expect(page.locator("#s-body")).to_contain_text("No resume needed to apply")
    employer_url = "https://boards.greenhouse.io/databricks/jobs/day-one-101"
    playwright.expect(page.locator("#s-body").get_by_role("link", name="Direct ATS Apply")).to_have_attribute("href", employer_url)
    application_requests = []

    def employer_fixture(route):
        application_requests.append((route.request.method, route.request.url))
        route.fulfill(content_type="text/html", body="<h1>Employer application page (isolated fixture)</h1>")

    page.context.route(employer_url, employer_fixture)
    with page.context.expect_page() as popup_info:
        page.locator("#s-body").get_by_role("link", name="Direct ATS Apply").click()
    popup = popup_info.value
    playwright.expect(popup.get_by_role("heading")).to_have_text("Employer application page (isolated fixture)")
    assert application_requests == [("GET", employer_url)]
    popup.close()
    page.get_by_role("button", name="Close drawer").click()
    page.get_by_role("button", name="Save this search", exact=True).click()
    page.reload()
    playwright.expect(page.locator(".restore-search")).to_have_count(1)
    page.locator(".restore-search").click()
    playwright.expect(page.locator("#main .card")).to_have_count(2)
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.resumeText") == ""
    assert not any("/api/apply/" in url for url in requests)
    for selector in ("#searchInput", "#main .card", "#savedSearches .restore-search"):
        bounds = page.locator(selector).first.bounding_box()
        assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= width


def test_nonmatch_recovery_retains_query_and_explains_older_updates(browser_app):
    page, _ = browser_app
    prepare_day_one_listings()
    open_app(page)
    page.get_by_role("textbox", name="Search openings").fill("Archives Hyderabad")
    playwright.expect(page.locator("#main")).to_contain_text("No roles match")
    playwright.expect(page.locator("#main")).to_contain_text("not every job available")
    page.get_by_role("button", name="Keep query, clear filters").click()
    playwright.expect(page.locator("#main .card")).to_have_count(1)
    playwright.expect(page.get_by_role("textbox", name="Search openings")).to_have_value("Archives Hyderabad")
    playwright.expect(page.locator("#main")).to_contain_text("Updated +48d after publish")
    page.get_by_role("button", name="Date evidence").click()
    playwright.expect(page.locator("#s-body")).to_contain_text("Older than 45 days or updated 21+ days")
    playwright.expect(page.locator("#s-body")).to_contain_text("not proof")
    page.get_by_role("button", name="Close drawer").click()
    page.get_by_role("textbox", name="Search openings").fill("Engineer Atlantis")
    playwright.expect(page.locator("#main")).to_contain_text("No roles match")
    page.get_by_role("button", name="Clear query, keep filters").click()
    playwright.expect(page.get_by_role("textbox", name="Search openings")).to_have_value("")
    playwright.expect(page.locator("#main .card").first).to_be_visible()
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.freshness") == ""


@pytest.mark.parametrize("width", [375, 1366])
def test_partial_source_then_failure_and_recovery_in_openings(browser_app, width):
    from jobos import live_index, seo

    page, _ = browser_app
    page.set_viewport_size({"width": width, "height": 812})
    board = next(b for b in live_index.load_public_catalog() if b["name"] == "NVIDIA")
    partial = {**board, "truncated": True}
    role = dict(title="Software Engineer · Synthetic fixture", location="Bengaluru, India",
                external_job_id="fixture", url="https://jobs.example.test/fixture",
                posted_at="Posted Yesterday", first_published_at="", age_days_fallback=1)
    undated = dict(role, title="Software Engineer · Undated fixture", external_job_id="undated",
                   url="https://jobs.example.test/undated", posted_at="", age_days_fallback=None)
    expect = playwright.expect
    card = page.locator(".job-card").filter(has_text="Synthetic fixture")
    unknown = page.locator(".job-card").filter(has_text="Undated fixture")
    for source, jobs, ok, label, detail in (
        (partial, [role, undated], True, "Partial feed coverage", "Partial feed coverage"),
        (board, [], False, "Source check failed · not known closed", "Latest source check failed"),
        (partial, [role, undated], True, "Partial feed coverage", "Partial feed coverage"),
        (board, [role, undated], True, "", ""),
    ):
        live_index._persist_batch_results([(source, jobs, ok)])
        seo.rebuild_seo_snapshot()
        page.goto("https://ghostless.test/?company=NVIDIA&loc=india&q=software%20engineer")
        if ok:
            expect(card).to_contain_text("FRESH · 1d")
        else:
            expect(card).to_contain_text("Last seen")
            expect(card).not_to_contain_text("FRESH")
            expect(card.get_by_role("button", name="Review link")).to_be_visible()
        expect(unknown).to_contain_text("AGE UNKNOWN")
        expect(unknown).not_to_contain_text("FRESH")
        if not label:
            expect(card.locator(".availability-note")).to_have_count(0)
            expect(unknown).to_contain_text("Original listing age is unknown")
            break
        expect(card.locator(".availability-note")).to_have_text(label)
        expect(unknown.locator(".availability-note")).to_have_text(label)
        opposite = "source check failed" if ok else "partial feed coverage"
        if width >= 1024:
            panel = page.locator("#inspector")
            expect(panel).to_contain_text(detail)
            expect(panel).not_to_contain_text(opposite, ignore_case=True)
            page.evaluate("navigator.clipboard.writeText = async text => { window.receipt = text; }")
            panel.get_by_role("button", name="Copy X-Ray Receipt").click()
            receipt = page.evaluate("window.receipt")
            assert detail in receipt and opposite not in receipt.lower()
        card.get_by_role("button", name="Date evidence").click()
        expect(page.locator("#s-body")).to_contain_text(detail)
        expect(page.locator("#s-body")).not_to_contain_text(opposite, ignore_case=True)
        page.keyboard.press("Escape")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_source_check_time_is_distinct_from_publication_and_failed_check_is_not_closure(browser_app):
    page, _ = browser_app
    conn = get_conn()
    conn.execute(
        "UPDATE jobs SET first_published_at = '2026-01-01T00:00:00Z', "
        "last_seen_at = '2026-12-01T08:30:00Z' WHERE company_name = 'Databricks'"
    )
    conn.execute(
        "UPDATE companies SET health_ok = 0, last_checked_at = '2026-12-02T09:00:00Z' WHERE name = 'Databricks'"
    )
    conn.commit()
    conn.close()
    open_app(page)
    # A failed check keeps the listing in inventory but never confirms it as Fresh.
    totals = page.evaluate("""() => Promise.all(['fresh_72h', 'all'].map(f =>
        fetch('/api/jobs?company=Databricks&q=Hyderabad&freshness=' + f).then(r => r.json()).then(d => d.total)))""")
    assert totals == [0, 1]
    select_hyderabad(page, recent=False)
    playwright.expect(page.locator("#main")).to_contain_text("Source check failed")
    playwright.expect(page.locator("#main")).to_contain_text("not known closed")
    page.get_by_role("button", name="Date evidence").click()
    playwright.expect(page.locator("#s-body")).to_contain_text("2026-01-01")
    playwright.expect(page.locator("#s-body")).to_contain_text("Last seen in employer feed: 2026-12-01 08:30:00 UTC")
    playwright.expect(page.locator("#s-body")).to_contain_text("Latest source check failed")


def test_unknown_dates_and_examples_are_not_presented_as_live_fresh_jobs(browser_app):
    page, _ = browser_app
    prepare_day_one_listings()
    conn = get_conn()
    conn.execute(
        "UPDATE jobs SET first_published_at = '', updated_at = '', posted_at = '', days_open = 0 "
        "WHERE url = 'https://boards.greenhouse.io/databricks/jobs/day-one-101'"
    )
    conn.execute(
        "UPDATE jobs SET url = 'https://example.com/demo-jobs/databricks/legacy' WHERE title LIKE '%Distributed Storage%'"
    )
    conn.commit()
    conn.close()
    open_app(page)
    playwright.expect(page.locator("#heroStrip")).not_to_contain_text("illustrative example")
    page.get_by_role("button", name="Try engineer Hyderabad").click()
    card = page.locator("#main .card").filter(has_text="AI Inference Platform")
    playwright.expect(card).to_contain_text("AGE UNKNOWN")
    playwright.expect(card).to_contain_text("Original listing age is unknown")
    playwright.expect(card).not_to_contain_text("RECENT")
    page.get_by_role("link", name="Discover", exact=True).click()
    page.get_by_role("textbox", name="Search openings").fill("Distributed Storage")
    playwright.expect(page.locator("#main")).to_contain_text("No roles match")
    playwright.expect(page.locator("#main .card")).to_have_count(0)


@pytest.mark.parametrize("width", [390, 1280])
def test_empty_live_index_retry_preserves_search_and_tracker(browser_app, monkeypatch, width):
    from jobos.live_index import LIVE_INDEX_STATE

    page, _ = browser_app
    page.set_viewport_size({"width": width, "height": 900})
    monkeypatch.setitem(LIVE_INDEX_STATE, "running", False)
    open_app(page)
    select_hyderabad(page)
    page.locator("#main").get_by_role("button", name="Save", exact=True).click()
    page.get_by_role("button", name="Save this search", exact=True).click()
    saved = page.evaluate(f"localStorage.getItem('{SEARCH_KEY}')")
    tracker = page.evaluate(f"localStorage.getItem('{TRACKER_KEY}')")
    conn = get_conn()
    conn.execute("UPDATE jobs SET url = 'https://example.com/demo-jobs/' || job_hash")
    conn.commit()
    conn.close()
    page.reload()
    page.locator(".restore-search").click()
    playwright.expect(page.locator("#main")).to_contain_text("Live listings unavailable")
    playwright.expect(page.locator("#main")).not_to_contain_text("No roles match")
    playwright.expect(page.locator("#main .card")).to_have_count(0)
    monkeypatch.setitem(LIVE_INDEX_STATE, "running", True)
    page.get_by_role("button", name="Check again", exact=True).click()
    playwright.expect(page.locator("#main")).to_contain_text("Indexing company listings")
    monkeypatch.setitem(LIVE_INDEX_STATE, "running", False)
    playwright.expect(page.locator("#main")).to_contain_text("Live listings unavailable", timeout=7000)
    conn = get_conn()
    conn.execute(
        "UPDATE jobs SET url = 'https://boards.greenhouse.io/databricks/jobs/real-301' "
        "WHERE company_name = 'Databricks' AND location = 'Hyderabad, India'"
    )
    conn.commit()
    conn.close()
    monkeypatch.setitem(LIVE_INDEX_STATE, "running", False)
    page.get_by_role("button", name="Check again", exact=True).click()
    playwright.expect(page.locator("#resultMeta")).to_contain_text("1 matching role")
    playwright.expect(page.get_by_role("textbox", name="Search openings")).to_have_value("Hyderabad")
    playwright.expect(page.get_by_label("Company filter")).to_have_value("Databricks")
    assert page.evaluate(f"localStorage.getItem('{SEARCH_KEY}')") == saved
    assert page.evaluate(f"localStorage.getItem('{TRACKER_KEY}')") == tracker
    page.route("**/api/stats/live**", lambda route: route.fulfill(status=503, json={"detail": "Unavailable"}))
    page.evaluate("async () => (await import('/static/js/job-actions.js')).retryLiveJobs()")
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.liveMetrics.active_jobs") == 1
    playwright.expect(page.locator("#resultMeta")).to_contain_text("1 matching role")


@pytest.mark.parametrize("browser_app", ["demo"], indirect=True)
def test_explicit_demo_keeps_examples_labeled_and_non_actionable(browser_app):
    page, _ = browser_app
    open_app(page)
    playwright.expect(page.locator("#liveNote")).to_contain_text("Demo Sandbox")
    playwright.expect(page.locator("#heroStrip")).to_contain_text("illustrative example")
    card = page.locator("#main .card").first
    playwright.expect(card).to_contain_text("EXAMPLE")
    playwright.expect(page.locator("#main").get_by_role("link", name="Direct Apply")).to_have_count(0)
    playwright.expect(card).not_to_contain_text("Posted salary")


@pytest.mark.parametrize("browser_app,width", [("demo", 390), ("demo", 1366)], indirect=["browser_app"])
def test_demo_keeps_search_saves_and_local_ranking_without_email_alerts(browser_app, width):
    page, requests = browser_app
    page.set_viewport_size({"width": width, "height": 844})
    page.goto("https://ghostless.test/?q=Ledger")
    expect = playwright.expect
    expect(page.locator("#resultMeta")).to_contain_text("1 matching role")
    page.get_by_role("button", name="Save this search", exact=True).click()
    expect(page.locator(".restore-search")).to_have_count(1)

    open_resume(page)
    page.locator("#resumeTextarea").fill("Python Kubernetes")
    page.get_by_role("button", name="Score & Rank Jobs Locally").click()
    expect(page.locator("#resultMeta")).to_contain_text("Ranked by local resume keywords")
    expect(page.locator(".readiness")).to_contain_text("skills detected locally")
    expect(page.locator(".alert-toggle, [data-skills-alert], #searchAlert form")).to_have_count(0)
    page.get_by_role("navigation", name="Main").get_by_role("link", name="Profile").click()
    profile = page.get_by_role("dialog", name="Profile")
    expect(profile).to_be_visible()
    expect(profile.get_by_role("button", name="Email alerts")).to_have_count(0)
    page.keyboard.press("Escape")
    page.locator("#searchInput").fill("NoSuchExampleRole")
    expect(page.locator("#main")).to_contain_text("No roles match")
    expect(page.locator("[data-search-alert]")).to_have_count(0)
    assert not any("/api/alerts/" in url for url in requests)


@pytest.mark.parametrize("browser_app", ["demo"], indirect=True)
def test_ghost_index_without_profiles_opens_the_selected_employers_roles(browser_app):
    page, requests = browser_app
    page.goto("https://ghostless.test/ghost-index")
    page.get_by_label("Minimum open roles").select_option("1")
    company = page.locator(".ghost-tbl .comp-btn").first
    name = company.inner_text()
    company.click()
    playwright.expect(page.locator("#resultMeta")).to_contain_text("matching roles at " + name)
    playwright.expect(page.locator(".job-card .comp-btn").first).to_have_text(name)
    assert not any(urlsplit(url).path.startswith("/companies/") for url in requests)


def test_ghost_index_deep_link_reload_and_return_to_openings(browser_app):
    page, _ = browser_app
    page.goto("https://ghostless.test/ghost-index")
    playwright.expect(page.locator("#heroStrip")).to_contain_text("Public Ghost Index")
    playwright.expect(page.locator("[data-view=ghost-index]")).to_have_class("seg-tab active")
    minimum = page.get_by_label("Minimum open roles")
    playwright.expect(minimum).to_have_value("10")
    playwright.expect(page.locator("#main")).to_contain_text("No companies match")
    page.reload()
    playwright.expect(page.locator("#heroStrip")).to_contain_text("Public Ghost Index")
    minimum.select_option("1")
    company = page.locator(".ghost-tbl .comp-btn").first
    path = company.get_attribute("href")
    assert path.startswith("/companies/")
    company.click()
    playwright.expect(page).to_have_url("https://ghostless.test" + path)
    page.get_by_role("navigation", name="Main").get_by_role("link", name="Discover").click()
    playwright.expect(page.locator("#resultMeta")).to_contain_text("matching role")
    assert page.url == "https://ghostless.test/"
    page.get_by_role("link", name="Insights", exact=True).click()
    assert page.url == "https://ghostless.test/ghost-index"
    page.get_by_role("link", name="Discover", exact=True).click()
    playwright.expect(page.locator("#resultMeta")).to_contain_text("matching role")
    assert page.url == "https://ghostless.test/"


@pytest.mark.parametrize("width", [390, 1280])
def test_tracker_storage_failure_preserves_previous_status_and_notes(browser_app, width):
    page, _ = browser_app
    page.set_viewport_size({"width": width, "height": 900})
    open_app(page)
    select_hyderabad(page)
    page.locator("#main").get_by_role("button", name="Save", exact=True).click()
    page.get_by_role("button", name="Date evidence").click()
    page.locator(".notes-area").fill("Synthetic interview note")
    playwright.expect(page.locator("#jobNotesStatus")).to_have_text("Note saved.")
    previous = page.evaluate(f"localStorage.getItem('{TRACKER_KEY}')")
    page.get_by_role("button", name="Close drawer").click()
    page.evaluate("""() => {
        Storage.prototype.setItem = () => { throw new DOMException('Full', 'QuotaExceededError'); };
    }""")
    page.evaluate("""async () => {
        const {S} = await import('/static/js/core.js');
        return (await import('/static/js/job-actions.js')).markJobStatus(S.loadedJobs[0].job_hash, 'APPLIED');
    }""")
    playwright.expect(page.locator("#toast")).to_contain_text("could not be saved")
    assert page.evaluate("""async () => {
        const {S} = await import('/static/js/core.js');
        return (await import('/static/js/storage.js')).getLocalStatus(S.loadedJobs[0].job_hash);
    }""") == "SAVED"
    assert page.evaluate(f"localStorage.getItem('{TRACKER_KEY}')") == previous
    page.reload()
    page.get_by_role("link", name="Tracker", exact=True).click()
    playwright.expect(page.locator("#main .card")).to_have_count(1)
    page.get_by_role("button", name="Date evidence").click()
    playwright.expect(page.locator(".notes-area")).to_have_value("Synthetic interview note")


@pytest.mark.parametrize("raw", ["{broken", "[]", "null", '{"invalid":null}'])
def test_corrupt_tracker_is_not_overwritten(browser_app, raw):
    page, _ = browser_app
    open_app(page)
    page.evaluate("([key, value]) => localStorage.setItem(key, value)", [TRACKER_KEY, raw])
    page.reload()
    playwright.expect(page.locator("#resultMeta")).to_contain_text("matching role")
    page.locator("#main").get_by_role("button", name="Save", exact=True).first.click()
    playwright.expect(page.locator("#toast")).to_contain_text("could not be read")
    assert page.evaluate(f"localStorage.getItem('{TRACKER_KEY}')") == raw


@pytest.mark.parametrize("width", [390, 1280])
def test_ghost_index_failure_is_retryable_without_false_zeroes(browser_app, width):
    page, _ = browser_app
    page.set_viewport_size({"width": width, "height": 900})
    open_app(page)
    page.route("**/api/ghost-index?**", lambda route: route.fulfill(status=503, json={"detail": "Unavailable"}))
    page.get_by_role("link", name="Insights", exact=True).click()
    playwright.expect(page.locator("#main [role=alert]")).to_contain_text("Could not load the Ghost Index")
    playwright.expect(page.locator("#resultMeta")).to_contain_text("unavailable")
    page.unroute("**/api/ghost-index?**")
    page.get_by_role("button", name="Retry Ghost Index").click()
    playwright.expect(page.locator("#main")).to_contain_text("No companies match")
    page.get_by_label("Minimum open roles").select_option("1")
    playwright.expect(page.locator("#main .ghost-tbl")).to_be_visible()
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.ghostData.total_companies") > 0


def synthetic_pdf(text, compressed, indirect_length=False, *, ascii85=False):
    import base64
    import zlib

    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    filters = b""
    if compressed:
        stream = zlib.compress(stream)
        filters = b" /Filter /FlateDecode"
    if ascii85:
        # ReportLab's normal PDF export wraps the compressed stream, without a <~ prefix.
        stream = base64.a85encode(stream) + b"~>"
        filters = b" /Filter [ /ASCII85Decode /FlateDecode ]"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        (b"<< /Length 6 0 R" if indirect_length else f"<< /Length {len(stream)}".encode())
        + filters + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    if indirect_length:
        objects.append(str(len(stream)).encode())
    data = b"%PDF-1.4\n"
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(data)
    data += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    data += b"".join(f"{offset:010} 00000 n \n".encode() for offset in offsets)
    return data + f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


@pytest.mark.parametrize("export", ["chromium", "ascii85", "mixed_fonts"])
def test_selectable_resume_pdf_matches_the_same_txt_locally(browser_app, export):
    page, requests = browser_app
    text = "Synthetic sample RSM8452. Skills: Python, Kubernetes, PostgreSQL, Docker, JavaScript."
    if export == "ascii85":
        pdf = synthetic_pdf(text, True, ascii85=True)
    else:
        body = text.replace("Python", "Py<b>thon</b>") if export == "mixed_fonts" else text
        page.set_content(f'<p style="font:11pt Arial,sans-serif">{body}</p>')
        pdf = page.pdf(format="Letter")
        assert b"/ToUnicode" in pdf and b"/Identity-H" in pdf
    page.set_viewport_size({"width": 390, "height": 844})
    open_app(page)
    open_resume(page)
    bodies = []
    page.on("request", lambda request: bodies.append(request.post_data_buffer or b""))

    def match(name, mime, data):
        with page.expect_file_chooser() as chooser:
            page.locator("#resumeDropzone").click()
        chooser.value.set_files({"name": name, "mimeType": mime, "buffer": data})
        playwright.expect(page.locator("#resumeTextarea")).to_have_value(text)
        playwright.expect(page.locator("#main .match-summary").first).to_be_visible()
        skills = page.locator("#resumeSkills .t-skill-hit").all_text_contents()
        assert set(skills) == {"python", "kubernetes", "postgresql", "docker", "javascript"}
        return page.locator("#main .job-card").evaluate_all("""cards => cards.map(card =>
            [card.dataset.job, card.querySelector('.match-summary')?.innerText])""")

    reference = match("sample.txt", "text/plain", text.encode())
    page.get_by_role("button", name="Clear Resume").click()
    playwright.expect(page.locator("#main .match-summary")).to_have_count(0)
    open_resume(page)
    assert match("sample.pdf", "application/pdf", pdf) == reference
    assert not any("RSM8452" in url for url in requests)
    assert not any(b"RSM8452" in body or b"%PDF-" in body for body in bodies)
    page.get_by_role("button", name="Clear Resume").click()
    playwright.expect(page.locator("#sheet")).to_have_attribute("aria-hidden", "true")
    page.reload()
    open_resume(page)
    playwright.expect(page.locator("#resumeTextarea")).to_have_value("")
    assert page.evaluate("localStorage.getItem('ghostless_resume_text')") is None


@pytest.mark.parametrize("format", ["txt", "md", "pdf", "compressed_pdf"])
@pytest.mark.parametrize("width", [390, 1280])
def test_resume_matching_upload_reload_clear_and_export_filters(browser_app, width, format):
    page, requests = browser_app
    bodies = []
    page.on("request", lambda request: bodies.append(request.post_data or ""))
    page.set_viewport_size({"width": width, "height": 900})
    open_app(page)
    page.get_by_role("textbox", name="Search openings").fill("engineer Bangalore")
    playwright.expect(page.locator("#main .card").first).to_be_visible()
    open_resume(page)
    resume = "SYNTHETIC_RESUME_PRIVATE_MARKER Python Kubernetes distributed systems PostgreSQL platform engineer."
    pdf = format in ("pdf", "compressed_pdf")
    page.locator("#resumeFileInput").set_input_files({
        "name": "synthetic.pdf" if pdf else f"synthetic.{format}",
        "mimeType": "application/pdf" if pdf else "text/plain",
        "buffer": synthetic_pdf(resume, format == "compressed_pdf") if pdf else resume.encode(),
    })
    playwright.expect(page.locator("#resumeBtn")).to_contain_text("Resume")
    playwright.expect(page.locator("#main .score-badge").first).to_be_visible()
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.sort") == "match"
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.resumeText") == resume
    assert not any("SYNTHETIC_RESUME_PRIVATE_MARKER" in value for value in requests + bodies)
    page.get_by_role("button", name="Close drawer").click()
    page.reload()
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.resumeText") == resume
    open_resume(page)
    page.get_by_role("button", name="Clear Resume", exact=False).click()
    playwright.expect(page.locator("#main .score-badge")).to_have_count(0)
    assert page.evaluate("localStorage.getItem('ghostless_resume_text')") is None
    page.get_by_role("textbox", name="Search openings").fill("engineer Hyderabad")
    playwright.expect(page.locator("#resultMeta")).to_contain_text("2 matching roles")
    export = page.get_by_title("Export CSV")
    href = export.get_attribute("href")
    assert "q=engineer+Hyderabad" in href and "freshness=no_ghost" in href


def test_readiness_clipboard_and_alert_only_use_curated_skills(browser_app):
    page, requests = browser_app
    page.set_viewport_size({"width": 390, "height": 844})
    open_app(page)
    page.evaluate("() => { navigator.clipboard.writeText = async text => { window.copied = text; }; }")
    page.get_by_role("button", name="Match Resume (100% Local PDF)").click()
    page.locator("#resumeTextarea").fill("CONFIDENTIAL_MARKER person@example.test Python Kubernetes")
    page.get_by_role("button", name="Score & Rank Jobs Locally").click()
    playwright.expect(page.locator(".readiness")).to_contain_text("skills detected locally")
    page.get_by_role("button", name="Copy Skill-Gap Snapshot").click()
    copied = page.evaluate("window.copied")
    assert "fresh ≤7d matches" in copied and "CONFIDENTIAL_MARKER" not in copied and "person@" not in copied
    page.get_by_role("button", name="Email me ≤72h matches").click()
    playwright.expect(page.locator("#searchAlert input")).to_be_focused()
    assert "python" in page.locator("#searchAlert strong").inner_text().lower()
    form = page.locator("#searchAlert form")
    skills = form.get_attribute("data-value")
    page.locator("#searchInput").fill("backend")
    page.locator("#filtersPanel > summary").click()
    page.get_by_label("Company filter").select_option("Stripe")
    playwright.expect(form).to_be_visible()
    playwright.expect(form).to_have_attribute("data-value", skills)
    playwright.expect(form).to_have_attribute("data-company", "")
    assert "CONFIDENTIAL_MARKER" not in page.evaluate("JSON.stringify(history.state)")
    assert not any("CONFIDENTIAL_MARKER" in url or "/api/alerts/" in url for url in requests)
    assert page.evaluate("document.documentElement.scrollWidth") == 390


def test_unreadable_pdf_keeps_existing_resume_and_offers_paste(browser_app):
    page, _ = browser_app
    open_app(page)
    original = "Synthetic Python infrastructure engineer"
    page.evaluate("async text => (await import('/static/js/resume-matcher.js')).setResumeText(text)", original)
    open_resume(page)
    page.locator("#resumeFileInput").set_input_files({
        "name": "synthetic-scanned.pdf", "mimeType": "application/pdf",
        "buffer": synthetic_pdf("", False),
    })
    playwright.expect(page.locator("#toast")).to_contain_text("Paste your resume text")
    feedback = page.locator("#resumeFileError")
    playwright.expect(feedback).to_contain_text("Your previous match is unchanged")
    playwright.expect(page.locator("#resumeTextarea")).to_have_value(original)
    assert page.evaluate("localStorage.getItem('ghostless_resume_text')") == original
    page.locator("#resumeTextarea").fill("Revised Python resume")
    playwright.expect(feedback).to_be_hidden()
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.resumeText") == original


def test_oversized_pdf_does_not_replace_draft_or_activate_a_match(browser_app, tmp_path):
    page, _ = browser_app
    open_app(page)
    open_resume(page)
    editor = page.locator("#resumeTextarea")
    editor.fill("Unsaved example")
    large = tmp_path / "large.pdf"
    large.write_bytes(synthetic_pdf("Python " + " " * 5_000_000, False))
    page.locator("#resumeFileInput").set_input_files(large)
    playwright.expect(page.locator("#resumeFileError")).to_contain_text("up to 5 MB")
    playwright.expect(editor).to_have_value("Unsaved example")
    assert page.evaluate("localStorage.getItem('ghostless_resume_text')") is None


def test_compressed_pdf_with_indirect_stream_length_ignores_delimiter_newline(browser_app):
    page, _ = browser_app
    open_app(page)
    text = "Synthetic Python Kubernetes platform engineer with distributed systems"
    open_resume(page)
    page.locator("#resumeFileInput").set_input_files({
        "name": "synthetic-indirect-length.pdf", "mimeType": "application/pdf",
        "buffer": synthetic_pdf(text, True, indirect_length=True),
    })
    playwright.expect(page.locator("#main .score-badge").first).to_be_visible()
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.resumeText") == text


@pytest.mark.parametrize("width", [390, 1280])
def test_pagination_previous_next_and_resume_rerank_starts_at_page_one(browser_app, width):
    page, _ = browser_app
    conn = get_conn()
    job = dict(conn.execute("SELECT * FROM jobs WHERE company_name = 'Databricks' LIMIT 1").fetchone())
    columns = ", ".join(job)
    placeholders = ", ".join("?" for _ in job)
    for index in range(45):
        extra = {
            **job, "job_hash": f"page-fixture-{index}", "title": f"Python Platform Engineer {index:02}",
            "url": f"https://boards.greenhouse.io/databricks/jobs/page-fixture-{index}",
        }
        conn.execute(f"INSERT INTO jobs ({columns}) VALUES ({placeholders})", list(extra.values()))
    conn.commit()
    conn.close()
    page.set_viewport_size({"width": width, "height": 900})
    open_app(page)
    grouping = page.get_by_role("button", name="1 per company")
    playwright.expect(grouping).to_have_attribute("aria-pressed", "true")
    companies = page.locator(".job-card .comp-btn").all_text_contents()
    assert len(companies) == len(set(companies)) > 1
    grouping.click()
    playwright.expect(grouping).to_have_attribute("aria-pressed", "false")
    playwright.expect(grouping).to_be_focused()
    playwright.expect(page.locator("#main .card")).to_have_count(40)
    page_one_titles = page.locator("#main .role-btn").all_text_contents()
    assert len(page_one_titles) == 40
    page.get_by_role("button", name="Next", exact=True).click()
    playwright.expect(page.locator(".pager")).to_contain_text("Page 2 of 2")
    assert not set(page_one_titles) & set(page.locator("#main .role-btn").all_text_contents())
    page.get_by_role("button", name="Previous", exact=True).click()
    playwright.expect(page.locator(".pager")).to_contain_text("Page 1 of 2")
    page.get_by_role("button", name="Next", exact=True).click()
    playwright.expect(page.locator(".pager")).to_contain_text("Page 2 of 2")
    open_resume(page)
    page.locator("#resumeTextarea").fill("Synthetic Python Kubernetes platform engineer")
    with page.expect_response("**/api/jobs?**page=1&page_size=120&**") as rerank:
        page.get_by_role("button", name="Score & Rank Jobs Locally").click()
    assert rerank.value.ok
    playwright.expect(page.locator("#main .card").first).to_be_visible()
    playwright.expect(page.locator("#main .match-summary .score-badge").first).to_be_visible()
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.page") == 1
    playwright.expect(page.locator(".pager")).to_contain_text("Page 1 of 1")
    page.get_by_role("link", name="Insights", exact=True).click()
    page.locator("select").last.select_option("25")
    playwright.expect(page.locator("#main .ghost-tbl")).to_be_visible()
    page.locator("select").last.select_option("1")


def test_resume_storage_failures_do_not_claim_success_or_clear_existing_resume(browser_app):
    page, _ = browser_app
    open_app(page)
    original = "Synthetic candidate Python platform engineer"
    page.evaluate("async text => (await import('/static/js/resume-matcher.js')).setResumeText(text)", original)
    page.evaluate("""() => {
        Storage.prototype.setItem = () => { throw new DOMException('Full', 'QuotaExceededError'); };
        Storage.prototype.removeItem = () => { throw new DOMException('Blocked', 'SecurityError'); };
    }""")
    open_resume(page)
    page.locator("#resumeTextarea").fill("Synthetic replacement Rust distributed systems engineer")
    page.get_by_role("button", name="Score & Rank Jobs Locally").click()
    playwright.expect(page.locator("#toast")).to_contain_text("could not be changed")
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.resumeText") == original
    page.get_by_role("button", name="Clear Resume").click()
    playwright.expect(page.locator("#toast")).to_contain_text("Previous browser data was kept")
    assert page.evaluate("localStorage.getItem('ghostless_resume_text')") == original
    page.reload()
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.resumeText") == original


def test_companies_failure_retry_and_empty_filter(browser_app):
    page, _ = browser_app
    open_app(page)
    page.route("**/api/companies?**", lambda route: route.fulfill(status=503, json={"detail": "Unavailable"}))
    page.locator("#toolbox > summary").click()
    page.get_by_role("button", name="Search companies").click()
    playwright.expect(page.locator("#main [role=alert]")).to_contain_text("Could not load companies")
    playwright.expect(page.locator("#resultMeta")).to_contain_text("unavailable")
    page.unroute("**/api/companies?**")
    page.get_by_role("button", name="Retry companies").click()
    playwright.expect(page.locator("#main .card").first).to_be_visible()
    page.locator("#dock input").fill("No such synthetic company")
    playwright.expect(page.locator("#main")).to_contain_text("No companies match your query")


@pytest.mark.parametrize("browser_app", ["live", "demo"], indirect=True)
def test_initial_jobs_do_not_wait_for_metrics_or_company_filters(browser_app):
    page, _ = browser_app
    pending = []
    page.route("**/api/stats**", lambda route: pending.append(route))
    page.route("**/api/companies?has_jobs=true&**", lambda route: pending.append(route))
    open_app(page)
    playwright.expect(page.locator("#main .role-btn").first).to_be_visible()
    assert sorted(route.request.url.split("/api/")[1] for route in pending) == [
        "companies?has_jobs=true&page_size=500&picker=true", "stats/live?summary=true",
    ]
    if page.evaluate("async () => (await import('/static/js/core.js')).S.mode") == "demo":
        playwright.expect(page.locator("#heroStrip")).to_contain_text("illustrative")
        playwright.expect(page.locator("#main .card").first).to_contain_text("EXAMPLE")
        playwright.expect(page.locator("#main a.apply-link")).to_have_count(0)
    else:
        playwright.expect(page.locator("#main a.apply-link").first).to_be_visible()

    page.get_by_role("textbox", name="Search openings").fill("engineer Hyderabad")
    playwright.expect(page.locator("#main .card")).to_have_count(2)
    for route in pending:
        route.fallback()
    playwright.expect(page.locator("#liveNote")).not_to_contain_text("Starting")
    playwright.expect(page.get_by_role("textbox", name="Search openings")).to_have_value("engineer Hyderabad")
    playwright.expect(page.locator("#main .card")).to_have_count(2)
    page.locator("#filtersPanel > summary").click()
    playwright.expect(page.get_by_label("Company filter").locator("option")).not_to_have_count(1)


def test_startup_auxiliary_failures_do_not_block_search(browser_app):
    page, _ = browser_app
    page.route("**/api/stats**", lambda route: route.fulfill(status=503, json={"detail": "Unavailable"}))
    page.route("**/api/companies?has_jobs=true&**", lambda route: route.fulfill(status=503, json={"detail": "Unavailable"}))
    open_app(page)
    page.get_by_role("textbox", name="Search openings").fill("engineer Hyderabad")
    playwright.expect(page.locator("#main .card")).to_have_count(2)
    playwright.expect(page.locator("#liveNote")).to_have_text("Index status unavailable")
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.mode") == "live_index"


@pytest.mark.parametrize("width", [320, 390, 1440])
def test_search_first_layout_navigation_and_secondary_views_fit(browser_app, width):
    page, _ = browser_app
    page.set_viewport_size({"width": width, "height": 844 if width < 600 else 900})
    page.emulate_media(reduced_motion="reduce")
    open_app(page)
    assert page.evaluate("document.documentElement.scrollWidth") == width
    for selector in ("[data-view]", "#searchInput", "#main .role-btn", "#main .apply-link"):
        bounds = page.locator(selector).first.bounding_box()
        assert 0 <= bounds["x"] < bounds["x"] + bounds["width"] <= width
    for button in page.locator(".command-nav a").all():
        bounds = button.bounding_box()
        assert min(bounds["width"], bounds["height"]) >= 44
        assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= width
    if width == 390:
        apply = page.locator("#main .apply-link").first.bounding_box()
        assert apply["y"] + apply["height"] <= 760
    if width == 1440:
        assert page.locator("#main .card").evaluate_all(
            "cards => cards.filter(c => c.getBoundingClientRect().bottom <= innerHeight).length"
        ) >= 2
    page.get_by_role("button", name="Date evidence").first.click()
    assert page.locator("#sheet").evaluate("el => el.scrollWidth <= el.clientWidth")
    assert page.locator("#s-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    page.keyboard.press("Escape")
    page.locator("#toolbox > summary").click()
    menu = page.locator(".tool-menu").bounding_box()
    assert menu["x"] >= 0 and menu["x"] + menu["width"] <= width
    page.keyboard.press("Escape")
    playwright.expect(page.locator("#toolbox > summary")).to_be_focused()
    page.locator("#resumeBtn").click()
    assert page.locator("#sheet").evaluate("el => el.scrollWidth <= el.clientWidth")
    assert page.locator("#s-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    for control in page.locator("#sheet button, #sheet textarea").all():
        bounds = control.bounding_box()
        assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= width
    page.keyboard.press("Escape")
    page.locator("#filtersPanel > summary").click()
    india = page.get_by_role("group", name="Location filter").get_by_role("button", name="India", exact=True)
    india.click()
    playwright.expect(page.locator("#filtersPanel")).to_have_attribute("open", "")
    playwright.expect(page.locator("#activeCriteria")).to_contain_text("India")
    playwright.expect(india).to_be_focused()
    page.locator("#filtersPanel > summary").click()
    playwright.expect(page.locator("#activeCriteria")).to_contain_text("India")

    for view in ("ghost-index", "companies", "tracker"):
        if view == "companies":
            page.locator("#toolbox > summary").click()
        page.locator(f"[data-view={view}]").click()
        playwright.expect(page.locator(f"[data-view={view}]")).to_have_attribute("aria-current", "page")
        playwright.expect(page.locator("#main .empty, #main .ghost-tbl, #main .card").first).to_be_visible()
        if view != "tracker":
            assert page.locator("#searchInput").bounding_box()["width"] >= 180
        assert page.evaluate("document.documentElement.scrollWidth") == width
    playwright.expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    page.locator("#themeBtn").click()
    playwright.expect(page.locator("html")).to_have_attribute("data-theme", "light")
    assert page.evaluate("document.documentElement.scrollWidth") == width


@pytest.mark.parametrize("browser_app", ["touch"], indirect=True)
def test_drawer_tap_then_escape_and_tab_keeps_card_position(browser_app):
    page, _ = browser_app
    page.set_viewport_size({"width": 390, "height": 844})
    page.emulate_media(reduced_motion="reduce")
    open_app(page)
    cards = page.locator(".opening-list .job-card")
    evidence = cards.nth(4).get_by_role("button", name="Date evidence")
    for nested in (False, True):
        evidence.evaluate("el => el.scrollIntoView({block:'center'})")
        position = page.evaluate("scrollY")
        assert position > 0
        evidence.tap()
        playwright.expect(page.get_by_role("button", name="Close drawer")).to_be_focused()
        if nested:
            page.locator("#sheet [data-command=resume]").tap()
            playwright.expect(page.locator("#resumeTextarea")).to_be_visible()
        page.keyboard.press("Escape")
        playwright.expect(evidence).to_be_focused()
        page.keyboard.press("Tab")
        playwright.expect(cards.nth(5).locator(".comp-btn")).to_be_focused()
        assert page.evaluate("scrollY") == position


def test_drawer_keyboard_trap_escape_and_return_focus(browser_app):
    page, _ = browser_app
    page.emulate_media(reduced_motion="reduce")
    open_app(page)
    page.keyboard.press("/")
    playwright.expect(page.locator("#searchInput")).to_be_focused()
    evidence = page.get_by_role("button", name="Date evidence").first
    evidence.click()
    close = page.get_by_role("button", name="Close drawer")
    playwright.expect(close).to_be_focused()
    assert page.locator("main").evaluate("el => el.inert")
    page.keyboard.press("Shift+Tab")
    playwright.expect(page.locator("#sheet .notes-area")).to_be_focused()
    page.keyboard.press("Tab")
    playwright.expect(close).to_be_focused()
    page.keyboard.press("/")
    playwright.expect(close).to_be_focused()
    page.keyboard.press("Escape")
    playwright.expect(evidence).to_be_focused()
    assert not page.locator("main").evaluate("el => el.inert")
    assert page.locator("#sheet").evaluate("el => el.inert")
    open_resume(page)
    page.keyboard.press("Escape")
    playwright.expect(page.locator("#resumeBtn")).to_be_focused()
    page.locator("#toolbox > summary").focus()
    page.keyboard.press("Enter")
    playwright.expect(page.locator("#exportCsv")).to_be_visible()
    page.keyboard.press("Escape")
    playwright.expect(page.locator("#toolbox")).not_to_have_attribute("open", "")


@pytest.mark.parametrize("width", [390, 1440])
def test_disclosed_job_actions_preserve_tracker_and_keyboard_focus(browser_app, width):
    page, requests = browser_app
    page.set_viewport_size({"width": width, "height": 900})
    open_app(page)
    select_hyderabad(page)
    card = page.locator("#main .card").first
    card.get_by_role("button", name="Save", exact=True).click()
    playwright.expect(card.get_by_role("button", name="Saved", exact=True)).to_be_focused()
    card.locator(".job-more > summary").click()
    assert card.get_by_role("link", name="Referrer").get_attribute("href").startswith(
        "https://www.linkedin.com/search/results/people/"
    )
    card.get_by_role("button", name="Done", exact=True).click()
    playwright.expect(card.locator(".job-more > summary")).to_be_focused()
    page.locator("[data-view=tracker]").click()
    page.get_by_role("button", name="Applied", exact=True).click()
    playwright.expect(page.locator("#main .card")).to_have_count(1)
    page.locator("#main .job-more > summary").click()
    page.get_by_role("button", name="Hide role", exact=True).click()
    playwright.expect(page.locator("#main")).to_contain_text("No applied roles yet")
    page.get_by_role("button", name="Hidden", exact=True).click()
    playwright.expect(page.locator("#main .card")).to_have_count(1)
    assert not any("/api/apply/" in url for url in requests)
