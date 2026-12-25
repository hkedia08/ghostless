"""Guest journeys using the isolated SQLite and in-process browser fixture."""

import pytest

import test_saved_searches as guest

browser_app = guest.browser_app
expect = guest.playwright.expect


def tab_to(page, target):
    for _ in range(20):
        page.keyboard.press("Tab")
        if target.evaluate("el => el === document.activeElement"):
            return
    expect(target).to_be_focused()


@pytest.mark.parametrize("browser_app", ["touch"], indirect=True)
def test_hero_keeps_search_and_first_result_reachable(browser_app):
    page, _ = browser_app
    page.emulate_media(reduced_motion="reduce")
    page.set_viewport_size({"width": 1366, "height": 768})
    with page.expect_response("**/static/first-light.svg*", timeout=5000) as artwork:
        guest.open_app(page)
    assert artwork.value.ok and artwork.value.headers["content-type"].startswith("image/svg+xml")

    query = page.get_by_label("Search openings")
    submit = page.locator(".search-form button[type=submit]")
    role = page.locator("#main .job-card .role-btn").first
    for theme in ("dark", "light"):
        if theme == "light":
            page.locator("#themeBtn").tap()
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        for width in (320, 390):
            page.set_viewport_size({"width": width, "height": 844})
            expect(page.locator("#heroStrip h1")).to_be_in_viewport(ratio=1)
            for target in (query, submit, role):
                # Check before Playwright can scroll a covered or displaced control into view.
                expect(target).to_be_in_viewport(ratio=1)
                assert target.evaluate("""el => {
                    const r = el.getBoundingClientRect();
                    return [r.left + 3, r.left + r.width / 2, r.right - 3].every(
                        x => el.contains(document.elementFromPoint(x, r.top + r.height / 2)));
                }"""), (theme, width, target)
            for control in (query, submit):
                box = control.bounding_box()
                assert min(box["width"], box["height"]) >= 44

    query.tap()
    expect(query).to_be_focused()
    page.keyboard.insert_text("Ledger")
    submit.tap()
    expect(role).to_contain_text("Ledger")
    expect(role).to_be_in_viewport(ratio=1)
    role.tap()
    expect(page.locator("#s-title")).to_contain_text("Ledger")


@pytest.mark.parametrize("browser_app,width", [("touch", 320), ("touch", 390)], indirect=["browser_app"])
def test_phone_saves_criteria_then_reopens_and_tracks_one_role(browser_app, width):
    page, requests = browser_app
    page.set_viewport_size({"width": width, "height": 844})
    guest.open_app(page)
    save = page.get_by_role("button", name="Save this search", exact=True)
    for _ in range(2):
        expect(save).to_be_in_viewport(ratio=1)
        assert " ".join(save.inner_text().split()) == "Save this search"
        assert save.bounding_box()["height"] >= 44
        assert page.locator(".quick-scroll .chip, .save-search, .alert-toggle").evaluate_all("""items =>
            items.every(el => {
                const r = el.getBoundingClientRect();
                return el.scrollWidth <= el.clientWidth + 1 && [r.left + 2, r.right - 2].every(
                    x => el.contains(document.elementFromPoint(x, r.top + r.height / 2)));
            })""")
        page.locator("#filtersPanel > summary").tap()

    query = page.get_by_label("Search openings")
    query.fill("engineer Hyderabad")
    page.get_by_role("group", name="Quick filters").get_by_role("button", name="India").tap()
    expect(page.locator("#main .job-card")).to_have_count(2)
    save.tap()
    expect(page.locator("#savedSearchStatus")).to_have_text("Search saved on this browser.")
    expect(page.locator("#cnt-tracker")).to_have_text("0")
    saved = page.evaluate("key => localStorage.getItem(key)", guest.SEARCH_KEY)
    page.locator("#navTracker").tap()
    expect(page.locator("#main")).to_contain_text("No saved roles yet")
    page.reload()
    page.get_by_role("button", name="View saved searches in Openings").tap()
    expect(query).to_have_value("")
    reopen = page.get_by_role("button", name="Reopen engineer Hyderabad")
    expect(reopen).to_contain_text("Reopen")
    expect(reopen).to_be_in_viewport(ratio=1)
    with page.expect_response("**/api/jobs?q=engineer+Hyderabad&loc=india&**"):
        reopen.tap()
    expect(query).to_have_value("engineer Hyderabad")
    expect(page.locator("#main")).to_be_focused()
    role = page.locator(".job-card").filter(has_text="AI Inference Platform")
    role.get_by_role("button", name="Date evidence").tap()
    expect(page.locator("#s-title")).to_contain_text("AI Inference Platform")
    page.get_by_role("button", name="Save to Tracker").tap()
    expect(page.locator("#cnt-tracker")).to_have_text("1")
    page.get_by_role("button", name="Close drawer").tap()
    page.locator("#navTracker").tap()
    expect(role).to_be_visible()
    assert page.evaluate("key => localStorage.getItem(key)", guest.SEARCH_KEY) == saved
    assert not any("/api/apply/" in url or "/api/alerts/" in url for url in requests)


@pytest.mark.parametrize("browser_app", ["touch"], indirect=True)
def test_tapping_interns_navigates_without_saving_a_search(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    page.evaluate("""document.documentElement.style.setProperty('--font', 'Verdana, "DejaVu Sans", sans-serif')""")
    link = page.get_by_role("link", name="Intern / New Grad")
    for width in (320, 366, 381, 390, 430, 601, 640):
        page.set_viewport_size({"width": width, "height": 844})
        for _ in range(2):
            assert link.evaluate("""el => {
                const r = el.getBoundingClientRect();
                const save = document.querySelector('.save-search').getBoundingClientRect();
                return r.right <= save.left && save.bottom <= document.querySelector('.quick-regions').getBoundingClientRect().top &&
                    [r.left + 2, r.left + r.width / 2, r.right - 2].every(
                        x => el.contains(document.elementFromPoint(x, r.top + r.height / 2)));
            }"""), width
            page.locator("#filtersPanel > summary").tap()

    page.set_viewport_size({"width": 390, "height": 844})
    box = link.bounding_box()
    page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    expect(page).to_have_url("https://ghostless.test/internships")
    assert page.evaluate("key => localStorage.getItem(key)", guest.SEARCH_KEY) is None


@pytest.mark.parametrize("width", [390, 768, 1366])
def test_keyboard_saves_while_waiting_and_recovers_from_empty_results(browser_app, width):
    page, _ = browser_app
    page.set_viewport_size({"width": width, "height": 900})
    guest.open_app(page)
    pending = []
    page.route("**/api/jobs?q=Ledger&**", lambda route: pending.append(route))
    page.keyboard.press("/")
    with page.expect_request("**/api/jobs?q=Ledger&**"):
        page.keyboard.insert_text("Ledger")
        page.keyboard.press("Enter")
    results = page.locator("#main")
    expect(results).to_have_attribute("aria-busy", "true")
    save = page.get_by_role("button", name="Save this search")
    tab_to(page, save)
    page.keyboard.press("Space")
    expect(save).to_be_focused()
    status = page.locator("#savedSearchStatus")
    expect(status).to_have_text("Search saved on this browser.")
    pending.pop().fulfill(json={"mode": "live_index", "index_state": "ready", "items": [], "total": 0, "page_size": 40})
    expect(results).to_contain_text("No roles match")
    expect(results).to_contain_text("Reopen this saved search")
    expect(results).not_to_have_attribute("aria-busy", "true")
    tab_to(page, results.get_by_role("button", name="Clear query, keep filters"))
    page.keyboard.press("Enter")
    expect(results).to_be_focused()
    expect(page.get_by_label("Search openings")).to_have_value("")
    expect(results.locator(".job-card").first).to_be_visible()
    page.keyboard.press("Tab")
    expect(results.locator(".job-card").first.get_by_role("button").first).to_be_focused()
    page.keyboard.press("/")
    page.keyboard.press("Control+a")
    page.keyboard.insert_text("http://127.0.0.1/fixture")
    expect(save).to_be_disabled()
    expect(status).to_be_empty()
    page.keyboard.press("Control+a")
    page.keyboard.insert_text("engineer")
    expect(save).to_be_enabled()
    expect(page.locator(".job-card").first).to_be_visible()
    page.reload()
    page.keyboard.press("/")
    tab_to(page, page.get_by_role("button", name="Reopen Ledger"))
    with page.expect_request("**/api/jobs?q=Ledger&**"):
        page.keyboard.press("Enter")
    expect(results).to_be_focused()
    pending.pop().fallback()
    evidence = results.get_by_role("button", name="Date evidence")
    expect(evidence).to_be_visible()
    tab_to(page, evidence)
    page.keyboard.press("Enter")
    expect(page.locator("#s-title")).to_contain_text("Ledger")
    page.keyboard.press("Escape")
    expect(evidence).to_be_focused()
