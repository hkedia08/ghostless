"""Openings controls with isolated browser storage and in-process HTTP."""

from urllib.parse import parse_qs, urlsplit

import test_saved_searches as guest

browser_app = guest.browser_app
expect = guest.playwright.expect


def params(url):
    return parse_qs(urlsplit(url).query, keep_blank_values=True)


def rss_link(page):
    page.evaluate("navigator.clipboard.writeText = async text => { window.copied = text; }")
    page.locator("#toolbox > summary").click()
    page.locator('[data-command="rss"]').click()
    page.wait_for_function("typeof window.copied === 'string'")
    return page.evaluate("window.copied")


def test_public_filters_round_trip_across_search_reload_saved_csv_and_rss(browser_app):
    page, requests = browser_app
    page.set_viewport_size({"width": 320, "height": 844})
    page.goto("https://ghostless.test/?q=engineer")
    expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    expect(page.locator("#experience")).to_be_hidden()
    page.locator(".alert-toggle").click()
    expect(page.locator("#searchAlert")).to_be_visible()
    page.locator("#filtersPanel > summary").press("Enter")
    page.locator("#experience").select_option("6+")
    expect(page.locator("#searchAlert")).to_be_hidden()
    page.locator("#salaryMin").fill("1500000")
    page.locator("#salaryMax").fill("3000000")
    page.get_by_label("Exclude companies", exact=True).fill("Acme, A&B")
    page.get_by_label("Exclude keywords", exact=True).fill("C++, QA_%")
    assert page.locator("#discoveryFields input[type=text], #discoveryFields select").evaluate_all("""fields =>
        fields.every(field => {
            const box = field.getBoundingClientRect();
            return box.left >= 0 && box.right <= innerWidth && box.height >= 44;
        })""")
    with page.expect_response("**/api/jobs?**exclude_industries=Insurance**") as response:
        industry = page.get_by_label("Exclude industries", exact=True)
        industry.fill("Insurance")
        industry.press("Enter")
    assert response.value.ok and "experience=6%2B" in response.value.url
    expect(page.locator("#main")).to_be_focused()
    expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    expect(page.locator("#activeCriteria")).to_contain_text("Exclude companies: Acme")
    expect(page.locator("#filterCount")).to_have_text(str(page.locator("#activeCriteria [data-remove-filter]").count()))
    assert page.evaluate("document.documentElement.scrollWidth") == 320
    page.locator(".alert-toggle").click()
    expect(page.locator("#searchAlert")).to_be_hidden()
    expect(page.locator("#savedSearchStatus")).to_contain_text("Save this search")
    page.locator(".save-search").click()
    expected = {
        "q": "engineer", "experience": "6+", "salary_min": "1500000", "salary_max": "3000000",
        "salary_currency": "INR", "exclude_companies": "Acme,A&B", "exclude_keywords": "C++,QA_%",
        "exclude_industries": "Insurance",
    }
    assert not any("/api/alerts/" in url for url in requests)
    with page.expect_response("**/api/jobs?**") as reloaded:
        page.reload()
    expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    expect(page.locator("#salaryMin")).to_have_value("1500000")
    with page.expect_response("**/api/jobs?**") as removed:
        page.locator('#activeCriteria [data-remove-filter="salary"]').click()
    without_pay = params(removed.value.url)
    assert not any(key.startswith("salary_") for key in without_pay)
    assert without_pay["experience"] == ["6+"]
    with page.expect_response("**/api/jobs?**") as restored:
        page.locator(".restore-search").click()
    expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    for url in (response.value.url, reloaded.value.url, restored.value.url,
                page.locator("#exportCsv").get_attribute("href"), rss_link(page)):
        query = params(url)
        assert all(query.get(k) == [v] for k, v in expected.items()), query


def test_strict_zero_results_and_invalid_criteria_never_fall_back_to_a_broader_query(browser_app):
    page, requests = browser_app
    page.goto("https://ghostless.test/?q=NotInIndex&experience=2-4&salary_currency=USD&salary_max=250000")
    results = page.locator("#main")
    expect(results).to_contain_text("Only disclosed annual pay in USD")
    expect(results).to_contain_text("no stated minimum experience")
    expect(results.locator("[data-search-alert]")).to_have_count(0)
    with page.expect_response("**/api/jobs?**") as relaxed:
        results.get_by_role("button", name="Remove salary filter").click()
    query = params(relaxed.value.url)
    assert "salary_currency" not in query and "salary_max" not in query
    assert query["experience"] == ["2-4"] and query["q"] == ["NotInIndex"]
    page.locator("#filtersPanel > summary").click()
    page.locator("#salaryMin").fill("120000")
    page.locator("#salaryMax").fill("90000")
    expect(page.locator("#salaryMax")).to_have_attribute("aria-invalid", "true")
    expect(page.locator(".save-search")).to_be_disabled()
    assert page.locator("#exportCsv").get_attribute("href") is None
    assert not any("salary_max=90000" in url for url in requests)
    page.locator("#salaryMax").clear()
    for value in ("x" * 81, ",".join(["x"] * 11), ",".join(["x" * 80] * 5), "a,,b"):
        page.get_by_label("Exclude keywords", exact=True).fill(value)
        expect(page.locator("#discoveryError")).to_contain_text("Excluded keywords")
    page.get_by_label("Exclude keywords", exact=True).press("Escape")
    expect(page.locator("#filtersPanel > summary")).to_be_focused()
    with page.expect_response("**/api/jobs?**") as reset:
        results.get_by_role("button", name="Reset Filters").click()
    assert not {"salary_min", "salary_currency", "experience", "exclude_keywords"} & params(reset.value.url).keys()
    expect(page.locator("#searchInput")).to_have_value("")
    expect(page.locator(".save-search")).to_be_enabled()
    requests.clear()
    page.goto("https://ghostless.test/?experience=0-2&experience=6%2B")
    expect(results).to_contain_text("appears more than once")
    assert not any("/api/jobs?" in url for url in requests)


def test_visit_cutoff_is_not_a_posting_date_and_does_not_slide_on_failure_or_edits(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    cutoff = page.locator("#indexedAfter")
    expect(cutoff).to_be_disabled()
    previous = page.evaluate("localStorage.getItem('ghostless_last_visit_v1')")
    assert previous.endswith("Z")
    page.route("**/api/jobs?**", lambda route: route.fulfill(status=503, json={"detail": "Unavailable"}), times=1)
    page.reload()
    expect(page.locator("#resultMeta")).to_have_text("Openings unavailable")
    assert page.evaluate("localStorage.getItem('ghostless_last_visit_v1')") == previous
    page.locator('[data-command="retry"]').click()
    expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    page.locator("#filtersPanel > summary").click()
    expect(page.locator("#indexHelp")).to_contain_text("not necessarily newly posted")
    with page.expect_response("**/api/jobs?**") as checked:
        cutoff.check()
    with page.expect_response("**/api/jobs?**") as edited:
        page.locator('[data-filter="loc"][data-value="india"]').click()
    expect(page.locator("#resultMeta")).to_contain_text("matching roles")
    for url in (checked.value.url, edited.value.url, page.locator("#exportCsv").get_attribute("href"), rss_link(page)):
        assert params(url)["indexed_after"] == [previous]


def test_local_hiding_counts_unique_rows_and_keeps_a_fully_hidden_page_navigable(browser_app):
    page, requests = browser_app
    guest.open_app(page)
    jobs = page.evaluate("async () => (await import('/static/js/core.js')).S.loadedJobs.slice(0, 4)")
    ids = [job["job_hash"] for job in jobs]
    page.evaluate("""([key, ids]) => localStorage.setItem(key, JSON.stringify({
        [ids[1]]: {status:'SAVED'}, [ids[2]]: {status:'APPLIED'}
    }))""", [guest.TRACKER_KEY, ids])

    def serve_page(route):
        number = int(params(route.request.url)["page"][0])
        route.fulfill(json={"mode": "live_index", "index_state": "ready", "page": number,
                            "page_size": 3, "total": 4, "items": jobs[:3] if number == 1 else jobs[3:]})

    page.route("**/api/jobs?**", serve_page)
    sent = []
    page.on("request", lambda r: sent.extend([r.url, r.post_data or ""]))
    page.reload()
    rows = page.locator(".opening-list .job-card")
    expect(rows).to_have_count(3)
    expect(rows.first).to_have_attribute("aria-current", "true")
    assert page.evaluate("localStorage.getItem('ghostless_viewed_v1')") is None
    page.keyboard.press("j")
    assert page.evaluate("JSON.parse(localStorage.getItem('ghostless_viewed_v1'))") == [ids[1]]
    rows.first.locator(".role-btn").click()
    page.locator("#filtersPanel > summary").click()
    before = sum("/api/jobs?" in url for url in sent)
    page.locator("#hideSaved").check()
    expect(rows).to_have_count(2)
    expect(rows.first).to_have_attribute("data-job", ids[0])
    page.locator("#hideViewed").check()
    expect(rows).to_have_count(1)
    page.locator("#hideApplied").check()
    assert sum("/api/jobs?" in url for url in sent) == before
    expect(page.locator("#resultMeta")).to_contain_text("4 matching roles before local filters · 0 shown, 3 hidden on this page")
    expect(page.locator("#main")).not_to_contain_text("No roles match")
    page.locator('[data-page="1"]').click()
    expect(rows.first).to_have_attribute("data-job", ids[3])
    expect(page.locator("#resultMeta")).to_contain_text("1 shown, 0 hidden on this page")
    page.locator(".save-search").click()
    sent.extend([page.locator("#exportCsv").get_attribute("href"), rss_link(page)])
    private = [*ids, "hide_viewed", "hide_saved", "hide_applied", "hideViewed", "hideSaved", "hideApplied"]
    assert not any(term in value for term in private for value in sent + requests)
    saved = page.evaluate("key => JSON.parse(localStorage.getItem(key)).items[0].filters", guest.SEARCH_KEY)
    assert saved["hideViewed"] and saved["hideSaved"] and saved["hideApplied"]
    state = page.evaluate("JSON.stringify(history.state)")
    assert not any(job_id in str(saved) or job_id in state for job_id in ids)
    page.locator(".restore-search").click()
    expect(page.locator("#main")).to_contain_text("All roles on this page are hidden")
    page.get_by_role("button", name="Clear local filters").click()
    expect(rows).to_have_count(3)
