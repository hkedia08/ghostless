"""First Light layout and guest navigation in the isolated browser fixture."""

from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import pytest

import test_saved_searches as guest
from jobos.db import get_conn

browser_app = guest.browser_app
expect = guest.playwright.expect


def test_desktop_placeholder_replaced_by_four_or_five_complete_roles(browser_app):
    page, _ = browser_app
    page.set_viewport_size({"width": 1440, "height": 900})
    page.emulate_media(reduced_motion="reduce")
    requests = []
    page.on("request", lambda request: requests.append(urlsplit(request.url)))
    pending = []
    page.route("**/api/jobs?**", lambda route: pending.append(route))
    with page.expect_request("**/api/jobs?**"):
        page.goto("https://ghostless.test/", wait_until="domcontentloaded")

    loading = page.locator('#main[aria-busy="true"] .loading-rows')
    expect(loading).to_be_visible()
    assert loading.evaluate("""el => getComputedStyle(el).animationName === 'none' &&
        getComputedStyle(el, '::before').backgroundImage !== 'none'""")
    expect(page.locator("#main [data-event=apply]")).to_have_count(0)
    pending.pop().fallback()
    expect(page.locator("#inspector h3")).to_be_visible()
    expect(page.locator(".index-context")).to_contain_text("ATS feeds")
    expect(page.locator(".loading-rows")).to_have_count(0)

    cards = page.locator(".opening-list .job-card")
    for theme in ("dark", "light"):
        if theme == "light":
            page.locator("#themeBtn").click()
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        fold = cards.evaluate_all("""cards => {
          const top = document.querySelector('header').getBoundingClientRect().bottom;
          const right = document.querySelector('#inspector').getBoundingClientRect().left;
          const whole = cards.filter(card => {
            const r = card.getBoundingClientRect();
            return r.top >= top && r.bottom <= innerHeight && r.left >= 0 && r.right <= right &&
              [...card.querySelectorAll('.comp-btn,.role-btn,.apply-link,[data-action],.evidence-button')].every(el => {
                const b = el.getBoundingClientRect();
                return b.width > 0 && b.height > 0 && b.top >= r.top && b.bottom <= r.bottom &&
                  el.contains(document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2));
              });
          });
          return {top:cards[0].getBoundingClientRect().top, complete:whole.length};
        }""")
        assert fold["top"] <= 310 and 4 <= fold["complete"] <= 5, fold
    mark = cards.first.locator(".company-avatar")
    expect(mark).to_be_visible()
    expect(mark).to_have_text("")
    assert mark.evaluate("el => getComputedStyle(el, '::before').maskImage !== 'none'")
    assert not {url.netloc for url in requests if url.netloc and url.netloc != "ghostless.test"}


@pytest.mark.parametrize("browser_app,width", [("touch", 320), ("touch", 390)], indirect=["browser_app"])
def test_phone_wraps_titles_and_keeps_actions_and_receipt_reachable(browser_app, width):
    page, _ = browser_app
    title = "Principal Engineer, " + "Infrastructure" * 4
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE jobs SET title=? WHERE company_name='Stripe'", (title,))
    page.set_viewport_size({"width": width, "height": 844})
    page.emulate_media(reduced_motion="reduce")
    page.goto("https://ghostless.test/?company=Stripe")
    card = page.locator(".opening-list .job-card").first
    role = card.locator(".role-btn")
    expect(role).to_have_text(title)
    expect(page.locator("#inspector")).to_be_hidden()

    for theme in ("dark", "light"):
        if theme == "light":
            page.locator("#themeBtn").tap()
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        for controls in (page.locator(".command-nav a, #themeBtn, #toolbox > summary"),
                         card.locator(".comp-btn, .role-btn, .apply-link, [data-action], .evidence-button")):
            assert controls.evaluate_all("""els => els.every(el => {
              const r = el.getBoundingClientRect();
              return r.left >= 0 && r.right <= innerWidth && Math.min(r.width, r.height) >= 44 &&
                el.scrollWidth <= el.clientWidth + 1 && el.scrollHeight <= el.clientHeight + 1 &&
                el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
            })"""), (width, theme)
        role.tap()
        sheet = page.get_by_role("dialog")
        expect(sheet.locator("#s-title")).to_have_text(title)
        expect(sheet.get_by_role("link", name="Direct ATS Apply")).to_have_attribute(
            "href", card.locator(".apply-link").get_attribute("href"))
        assert page.locator("#sheet, #s-body, #s-title").evaluate_all(
            "els => els.every(el => el.scrollWidth <= el.clientWidth + 1)")
        page.keyboard.press("Escape")
        expect(role).to_be_focused()


def test_guest_matches_and_profile_work_from_public_pages(browser_app):
    page, requests = browser_app
    page.goto("https://ghostless.test/check")
    nav = page.get_by_role("navigation", name="Main")
    nav.get_by_role("link", name="Matches").click()
    expect(page).to_have_url("https://ghostless.test/#matches")
    page.reload()
    expect(nav.get_by_role("link", name="Matches")).to_have_attribute("aria-current", "page")
    expect(page.get_by_label("Required phrases")).to_be_visible()
    expect(page.locator("#plainGoal")).to_be_hidden()
    resume = page.get_by_role("button", name="Match resume locally")
    resume.click()
    expect(page.locator("#resumeTextarea")).to_be_visible()
    page.keyboard.press("Escape")
    expect(resume).to_be_focused()

    page.goto("https://ghostless.test/internships")
    nav.get_by_role("link", name="Profile").click()
    profile = page.get_by_role("dialog", name="Profile")
    profile.get_by_role("button", name="Appearance").click()
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    profile.get_by_role("button", name="Search filters").click()
    expect(page.locator("#filtersPanel[open] > summary")).to_be_focused()
    page.locator("#searchInput").fill("Ledger")
    expect(page.locator("#resultMeta")).to_have_text("1 matching roles")
    page.evaluate("navigator.clipboard.writeText = async text => { window.feed = text; }")
    page.locator("#toolbox > summary").click()
    page.get_by_role("button", name="Copy filtered RSS feed").click()
    feed = urlsplit(page.evaluate("window.feed"))
    assert feed.path == "/api/feed.xml" and parse_qs(feed.query)["q"] == ["Ledger"]
    assert parse_qs(urlsplit(page.locator("#exportCsv").get_attribute("href")).query)["q"] == ["Ledger"]
    nav.get_by_role("link", name="Profile").click()
    profile.get_by_role("button", name="Email alerts").click()
    expect(page.locator("#searchAlert input")).to_be_focused()
    expect(page.locator("#searchAlert form")).to_have_attribute("data-value", "Ledger")
    assert not any("/auth/" in url or "/api/alerts/subscribe" in url for url in requests)
