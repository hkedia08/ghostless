"""Browser regressions using the real FastAPI app and isolated synthetic job data.

Requires the optional Playwright package and its Chromium browser.
All browser requests are routed in-process; no server or external service is used.
"""

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from jobos.db import get_conn
from jobos.demo_seed import seed_demo_db
from jobos.server import app

playwright = pytest.importorskip("playwright.sync_api")

SEARCH_KEY = "ghostless_saved_searches_v1"
TRACKER_KEY = "ghostless_tracker_v3"


@pytest.fixture()
def browser_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request):
    demo = getattr(request, "param", "live") == "demo"
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "searches.db"))
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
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
        context = browser.new_context()
        errors = []
        requests = []
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))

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
                headers={"content-type": route.request.headers.get("content-type", "")},
            )
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        context.route("**/*", serve)
        yield page, requests
        context.close()
        browser.close()
        assert not errors, errors


def open_app(page):
    page.goto("http://ghostless.test/")
    playwright.expect(page.locator("#resultMeta")).to_contain_text("matching roles")


def select_hyderabad(page):
    page.get_by_role("textbox", name="Search openings").fill("Hyderabad")
    page.get_by_role("group", name="Location filter").get_by_role("button", name="India", exact=True).click()
    page.get_by_role("group", name="Freshness filter").get_by_role("button", name="Recent (0-3d)", exact=True).click()
    page.get_by_role("button", name="1 / Company", exact=True).click()
    page.get_by_label("Company filter").select_option("Databricks")
    page.get_by_label("Sort openings").select_option("score")
    playwright.expect(page.locator("#resultMeta")).to_contain_text("1 matching roles")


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
        "freshness": "fresh_72h", "one_per_company": True, "sort": "score",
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
    playwright.expect(page.locator("#resultMeta")).to_contain_text("1 matching roles")
    assert page.evaluate("S.page") == 1
    playwright.expect(page.locator("#savedSearchStatus")).to_have_text("Search restored.")
    assert page.evaluate("S.loc") == "india"
    assert page.evaluate("S.freshness") == "fresh_72h"
    assert page.evaluate("S.one_per_company") is True
    assert any("q=Hyderabad" in url and "one_per_company=true" in url and "page=1" in url for url in requests)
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
    page.get_by_role("button", name="Tracker", exact=False).click()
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
    assert page.evaluate("searchFilters()") == filters


def test_restoring_search_ignores_outdated_response(browser_app):
    page, _ = browser_app
    open_app(page)
    select_hyderabad(page)
    page.get_by_role("button", name="Save this search", exact=True).click()
    delayed = []
    page.route("**/api/jobs?**", lambda route: delayed.append(route) if "q=outdated" in route.request.url else route.fallback())
    page.get_by_role("textbox", name="Search openings").fill("outdated")
    with page.expect_request("**/api/jobs?q=outdated&**"):
        page.evaluate("() => { clearTimeout(debounceTimer); window.pendingRender = renderMain(); }")
    page.locator(".restore-search").click()
    playwright.expect(page.locator("#resultMeta")).to_contain_text("1 matching roles")
    assert len(delayed) == 1
    delayed[0].fulfill(json={"items": [], "total": 0, "page_size": 40})
    page.evaluate("window.pendingRender")
    playwright.expect(page.locator("#resultMeta")).to_contain_text("1 matching roles")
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
    playwright.expect(page.locator("#main")).to_contain_text("does not confirm active hiring")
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
    assert page.evaluate("S.resumeText") == ""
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
    playwright.expect(page.locator("#main")).to_contain_text("Possible repost")
    page.get_by_role("button", name="Date evidence").click()
    playwright.expect(page.locator("#s-body")).to_contain_text("Older than 45 days or updated 21+ days")
    playwright.expect(page.locator("#s-body")).to_contain_text("not proof")
    page.get_by_role("button", name="Close drawer").click()
    page.get_by_role("textbox", name="Search openings").fill("Engineer Atlantis")
    playwright.expect(page.locator("#main")).to_contain_text("No roles match")
    page.get_by_role("button", name="Clear query, keep filters").click()
    playwright.expect(page.get_by_role("textbox", name="Search openings")).to_have_value("")
    playwright.expect(page.locator("#main .card").first).to_be_visible()
    assert page.evaluate("S.freshness") == ""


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
    select_hyderabad(page)
    playwright.expect(page.locator("#main")).to_contain_text("Last seen in employer feed: 2026-12-01 08:30:00 UTC")
    playwright.expect(page.locator("#main")).to_contain_text("Latest source check failed")
    playwright.expect(page.locator("#main")).to_contain_text("not known closed")
    page.get_by_role("button", name="Date evidence").click()
    playwright.expect(page.locator("#s-body")).to_contain_text("2026-01-01")
    playwright.expect(page.locator("#s-body")).to_contain_text("Last seen in employer feed: 2026-12-01 08:30:00 UTC")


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
    playwright.expect(card).to_contain_text("original listing age is unknown")
    playwright.expect(card).not_to_contain_text("RECENT")
    page.get_by_role("button", name="Openings", exact=False).click()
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
    playwright.expect(page.locator("#resultMeta")).to_contain_text("1 matching roles")
    playwright.expect(page.get_by_role("textbox", name="Search openings")).to_have_value("Hyderabad")
    playwright.expect(page.get_by_label("Company filter")).to_have_value("Databricks")
    assert page.evaluate(f"localStorage.getItem('{SEARCH_KEY}')") == saved
    assert page.evaluate(f"localStorage.getItem('{TRACKER_KEY}')") == tracker
    page.route("**/api/stats/live", lambda route: route.fulfill(status=503, json={"detail": "Unavailable"}))
    page.evaluate("retryLiveJobs()")
    assert page.evaluate("S.liveMetrics.active_jobs") == 1
    playwright.expect(page.locator("#resultMeta")).to_contain_text("1 matching roles")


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


def test_ghost_index_deep_link_reload_and_return_to_openings(browser_app):
    page, _ = browser_app
    page.goto("http://ghostless.test/ghost-index")
    playwright.expect(page.locator("#heroStrip")).to_contain_text("Public Ghost Index")
    playwright.expect(page.locator("[data-view=ghost-index]")).to_have_class("seg-tab active")
    playwright.expect(page.locator("#main .ghost-tbl")).to_be_visible()
    page.reload()
    playwright.expect(page.locator("#heroStrip")).to_contain_text("Public Ghost Index")
    page.locator(".ghost-tbl .comp-btn").first.click()
    playwright.expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    assert page.url == "http://ghostless.test/"
    page.get_by_role("button", name="Ghost Index", exact=False).click()
    assert page.url == "http://ghostless.test/ghost-index"
    page.get_by_role("button", name="Openings", exact=False).click()
    playwright.expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    assert page.url == "http://ghostless.test/"
