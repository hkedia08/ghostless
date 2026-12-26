"""Check server-rendered discovery, filtered search, and explicit account handoff in Chromium."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from queue import Queue
from urllib.parse import urlsplit

import pytest

import test_accounts_browser as accounts
from jobos import analytics, checker, company_requests, scout, seo
from jobos.db import get_conn
from jobos.saas import billing, email
from jobos.saas.routes import RUNTIME

live = accounts.live
expect = accounts.expect
VIEWPORTS = [(390, 844), (430, 932), (768, 1024), (1366, 900)]


@pytest.fixture
def outbox(live, monkeypatch):
    # The 202 response can arrive before the server's background confirmation task runs.
    messages = Queue()
    monkeypatch.setattr(RUNTIME.db, "email", email.Config("resend", "from@example.test", key="re_test"))
    monkeypatch.setattr(email, "send", lambda cfg, to, subject, text, **kw: messages.put((text, kw["unsubscribe"])))
    return messages


def _assert_whole_pills(page):
    clipped = page.locator(".quick-scroll .chip").evaluate_all("""chips => chips.filter(chip => {
      const box = chip.getBoundingClientRect();
      const visible = x => chip.contains(document.elementFromPoint(x, box.y + box.height/2));
      return box.width <= 0 || chip.scrollWidth > chip.clientWidth + 1 ||
        !visible(box.left + 3) || !visible(box.right - 3);
    }).map(chip => chip.innerText)""")
    assert not clipped, clipped


def test_saas_topbar_fits_before_and_after_sign_in(live):
    browser, origin = live
    page, errors = accounts.new_page(browser, origin, width=1366, height=768)
    page.emulate_media(reduced_motion="reduce")
    expect(page.locator("#accountBtn")).to_have_text("Sign in")
    failures = []
    for name in ("", "Harsh Kedia", "Alexander Hamilton"):
        if name == "Harsh Kedia":
            accounts.sign_in(page, "topbar")
            accounts.onboard(page, name)
            expect(page.locator("#wsTab")).to_be_visible()
        page.evaluate("""name => {
          document.getElementById('cnt-tracker').textContent = '12';
          if (name) {
            document.getElementById('accountBtn').textContent = name;
            document.getElementById('cnt-inbox').textContent = name === 'Harsh Kedia' ? '3' : '12';
          }
        }""", name)
        for width in (320, 366, 375, 380, 390, 1024, 1100, 1180, 1200, 1250, 1280, 1366):
            page.set_viewport_size({"width": width, "height": 844})
            geometry = page.evaluate("""() => {
              const rect = selector => document.querySelector(selector).getBoundingClientRect();
              const nav = document.querySelector('.command-nav');
              return {
                gap: rect('.nav-right').left - rect('.brand').right,
                account: rect('#accountBtn').height, theme: rect('#themeBtn').height,
                right: rect('#themeBtn').right, accountWidth: rect('#accountBtn').width,
                clipped: nav.scrollWidth - nav.clientWidth, links: nav.querySelectorAll('a').length
              };
            }""")
            if (geometry["gap"] < 4 or geometry["right"] > width or geometry["accountWidth"] < 44
                    or geometry["account"] != 44 or geometry["theme"] != 44 or geometry["links"] != 5
                    or geometry["clipped"] > 0):
                failures.append(f"{name or 'guest'} at {width}px: {geometry}")
    assert not failures, "\n".join(failures)
    assert not errors, errors


@pytest.mark.parametrize("width", [390, 1366])
def test_observation_labels_and_company_request_preview(live, monkeypatch, width):
    browser, origin = live
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE jobs SET external_job_id='42',lineage_repost_count=2,"
                     "lineage_first_seen_at='2025-01-01T00:00:00Z' WHERE company_name='Stripe'")
    seo.rebuild_seo_snapshot()
    urls = []

    async def probe(url):
        urls.append(url)
        return (b'{"jobs":[{"title":"Engineer <b>candidate</b>", "id":89,'
                b'"absolute_url":"https://job-boards.greenhouse.io/sample/jobs/89"}]}')

    monkeypatch.setattr(company_requests, "safe_pinned_request", probe)
    page, errors = accounts.new_page(browser, origin, width=width, height=844)
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    role = page.locator(".job-card").filter(has_text="Stripe").first
    expect(role).to_contain_text("Relisted 2×")
    role.locator(".role-btn").click()
    panel = page.locator("#sheet" if width == 390 else "#inspector")
    expect(panel.locator(".history-note")).to_contain_text("First seen by Ghostless")
    expect(panel.locator(".history-note")).to_contain_text("not a hire")
    for path in ("/companies", "/check"):
        page.goto(origin + path)
        field = page.get_by_label("Company to request")
        field.fill("https://job-boards.greenhouse.io/sample?tracking=ignore")
        page.get_by_role("button", name="Request board").click()
        result = page.locator("#request-board [role=status]")
        expect(result).to_contain_text("Engineer <b>candidate</b>")
        expect(result.locator("a")).to_have_attribute("href", "/check/greenhouse/sample/89")
        expect(result.locator("b")).to_have_count(0)
        accounts.no_horizontal_overflow(page)
    assert len(urls) == 1 and not errors


def test_command_bar_first_fold_and_unified_brand(live):
    browser, origin = live
    page, errors = accounts.new_page(browser, origin, width=1366, height=768)
    page.emulate_media(reduced_motion="reduce")
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    paths = ["/", "/#matches", "/#tracker", "/ghost-index", "/#profile"]

    def geometry():
        links = page.locator(".command-nav a")
        assert links.evaluate_all("links => links.map(a => a.getAttribute('href'))") == paths
        expect(links).to_have_text(["Discover", "Matches", "Tracker", "Insights", "Profile"])
        assert page.locator("header").bounding_box()["height"] == 60
        assert page.locator(".topbar").bounding_box()["width"] == 1216
        logo = page.locator(".topbar .brand svg")
        assert logo.bounding_box()["width"] == logo.bounding_box()["height"] == 30
        return page.locator("header, .brand, .command-nav a, #themeBtn").evaluate_all(
            "els => els.map(el => {const {x,y,width,height}=el.getBoundingClientRect(); return [x,y,width,height]})")

    expect(page.locator("#inspector h3")).to_be_visible()
    before = geometry()
    assert page.locator(".openings").bounding_box()["y"] <= 300
    assert page.locator(".opening-list article").evaluate_all(
        "cards => cards.filter(el => el.getBoundingClientRect().bottom <= innerHeight).length") >= 3
    apply = page.locator("#inspector a[data-event=apply]")
    for control in (page.locator("#inspector .listing-timeline"), apply):
        expect(control).to_be_in_viewport(ratio=1)
        assert control.bounding_box()["y"] + control.bounding_box()["height"] <= 768
    card = page.locator(".opening-list .job-card").first
    expect(card).to_contain_text("FRESH · 0d")
    assert card.locator(".age-meter").evaluate("""el => {
      const bar = el.firstElementChild;
      return bar.getBoundingClientRect().width >= .8 * el.getBoundingClientRect().width &&
             getComputedStyle(bar).backgroundColor === 'rgb(16, 185, 129)';
    }""")
    assert page.locator(".opening-list .apply-link").evaluate_all("""links =>
      getComputedStyle(links[0]).backgroundColor !== getComputedStyle(links[1]).backgroundColor""")
    modules = page.evaluate("""() => performance.getEntriesByType('resource')
      .map(r => new URL(r.name)).filter(url => url.pathname.startsWith('/static/js/'))
      .map(url => [url.pathname, url.searchParams.get('v')])""")
    assert len(modules) == len({path for path, _ in modules}) >= 13
    assert len({version for _, version in modules}) == 1 and modules[0][1]
    assert page.evaluate("""async () => (await import('/static/js/core.js')).S.loadedJobs.length > 0""")
    assert page.evaluate("""async () => {
      const {freshnessBadge} = await import('/static/js/feeds-metrics.js');
      return [['FRESH', 0], ['FRESH', 1], ['FRESH', 3], ['ACTIVE', 4], ['ACTIVE', 21],
              ['AGING', 22], ['AGING', 45], ['GHOST', 46], ['GHOST', 35]].map(([tier, days]) => {
        const el = document.createElement('div');
        el.innerHTML = freshnessBadge({first_published_at:'2025-01-01', updated_at:'2025-01-25',
          date_known:1, days_open:days, freshness_tier:tier}, true);
        return parseFloat(el.querySelector('.age-meter i').style.width);
      });
    }""") == [100, 92, 82, 75, 55, 45, 25, 12, 12]
    page.locator("#toolbox > summary").click()
    expect(page.locator("#toolbox").get_by_role("link", name="Check URL")).to_have_attribute("href", "/check")
    expect(page.locator("#toolbox").get_by_role("link", name="Internships")).to_have_attribute("href", "/internships")
    expect(page.locator("footer").get_by_role("link", name="Company directory")).to_have_attribute("href", "/companies")
    page.get_by_role("link", name="Check URL").click()
    expect(page).to_have_url(origin + "/check")
    assert geometry() == before
    expect(page.locator("main")).not_to_contain_text("Questions?")
    for path in ("/favicon.svg", "/og-image.svg"):
        image = page.request.get(origin + path)
        assert image.status == 200 and image.headers["content-type"].startswith("image/svg+xml")
        assert image.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        assert image.headers["cache-control"] == "public, max-age=86400"
        assert "M11 38.89V26A19" in image.text() and "#10b981" in image.text()
    page.goto(origin + "/og-image.svg")
    assert page.locator("text").evaluate_all("nodes => nodes.length > 0 && nodes.every(el => el.getBoundingClientRect().right <= innerWidth - 64)")
    page.set_viewport_size({"width": 390, "height": 844})
    for path in ["/", "/check", "/internships", "/ghost-index", "/report", "/companies/stripe", "/jobs/india"]:
        page.goto(origin + path)
        expect(page.locator('link[rel=icon]')).to_have_attribute("href", "/favicon.svg")
        active = page.locator('.command-nav [aria-current="page"]')
        expect(active).to_be_in_viewport(ratio=1)
        box = active.bounding_box()
        assert box["width"] >= 44 and box["height"] == 44
        accounts.no_horizontal_overflow(page)
        if path == "/":
            expect(page.locator(".opening-list .apply-link").first).to_be_visible()
            box = page.locator("#main .apply-link").first.bounding_box()
            assert box["y"] + box["height"] <= 760
            _assert_whole_pills(page)
        elif path == "/ghost-index":
            assert page.locator("#ghostSortSelect, #ghostMinJobsSelect").evaluate_all("""els => {
              const ctx = document.createElement('canvas').getContext('2d');
              return els.length === 2 && els.every(el => {
                ctx.font = getComputedStyle(el).font;
                return [...el.options].every(opt => ctx.measureText(opt.text).width + 36 <= el.clientWidth);
              });
            }""")
    assert not errors, errors


def test_configured_guest_header_keeps_sign_in_and_tracker_reachable(live):
    browser, origin = live
    page, errors = accounts.new_page(browser, origin)
    page.goto(origin + "/internships")
    header = page.locator("header")
    login = header.get_by_role("link", name="Sign in")
    expect(login).to_have_attribute("href", "/auth/login?next=%2Finternships")
    for width in (320, 360, 1366):
        page.set_viewport_size({"width": width, "height": 800})
        expect(header.get_by_role("link", name="Tracker")).to_be_in_viewport(ratio=1)
        expect(login).to_be_in_viewport(ratio=1)
    login.click()
    expect(page.get_by_role("heading", name="Test identity provider")).to_be_visible()
    assert not errors


def test_command_paste_does_not_search_or_store_job_urls(live, monkeypatch):
    browser, origin = live
    checker._cache.clear()
    monkeypatch.setattr(checker, "_fetch", lambda _: {"title": "Software Engineer", "id": 891})
    page, errors = accounts.new_page(browser, origin, width=1366, height=768)
    urls = []
    page.on("request", lambda r: urls.append(r.url))
    field = page.get_by_label("Search openings")
    field.fill("https://www.linkedin.com/jobs/view/123")
    page.get_by_role("button", name="Check age").click()
    expect(page.locator("#urlCheckStatus")).to_contain_text("Click Apply")
    field.fill("engineer")
    expect(page.locator("#urlCheckStatus")).to_be_empty()
    url = "https://boards.greenhouse.io/stripe/jobs/891?source=private-marker"
    with page.expect_response("**/api/check-url") as check:
        field.evaluate("""(el, url) => {
          el.value = url;
          el.dispatchEvent(new InputEvent('input', {inputType:'insertFromPaste', bubbles:true}));
        }""", url)
    assert check.value.request.post_data_json == {"url": url}
    expect(page).to_have_url(origin + "/check/greenhouse/stripe/891")
    assert not any("private-marker" in value or "linkedin.com" in value for value in urls)
    assert not errors, errors


@pytest.mark.parametrize("width,height", VIEWPORTS)
def test_nonce_pages_complete_pills_and_one_click_receipt(live, monkeypatch, width, height):
    browser, origin = live
    checker._cache.clear()
    posted = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    monkeypatch.setattr(checker, "_fetch", lambda url: {"id": 991, "title": "Software Engineer Intern", "first_published": posted})
    accounts.add_listing("student-991", "Software Engineer Intern")
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE jobs SET url='https://boards.greenhouse.io/stripe/jobs/991',first_published_at=?"
                     " WHERE job_hash='student-991'", (posted,))
    seo.rebuild_seo_snapshot()
    page, errors = accounts.new_page(browser, origin, width=width, height=height)
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("response", lambda res: errors.append((res.url, res.status)) if res.status >= 400 else None)
    page.emulate_media(reduced_motion="reduce")
    for theme in ("dark", "light"):
        if theme == "light":
            page.locator("#themeBtn").click()
        for path in ("/", "/internships", "/report", "/ghost-index", "/companies/stripe", "/jobs/india", "/check"):
            page.goto(origin + path)
            expect(page.locator("html")).to_have_attribute("data-theme", theme)
            expect(page.locator("h1")).to_be_visible()
            if path == "/":
                expect(page.locator("#main .apply-link").first).to_be_visible()
                expect(page.locator(".quick-scroll .chip")).to_have_count(7)
                if width == 390:
                    box = page.locator("#main .apply-link").first.bounding_box()
                    assert box["y"] + box["height"] <= 760
                for _ in range(2):
                    _assert_whole_pills(page)
                    page.locator("#filtersPanel summary").click()
            if path == "/ghost-index":
                expect(page.locator(".flag-split")).to_be_visible()
            if path == "/check":
                page.get_by_role("link", name="Fresh ≤3d").click()
                expect(page).to_have_url(origin + "/check/greenhouse/stripe/991")
                expect(page.locator("h2")).to_contain_text("FRESH")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (path, width, theme)
    assert not errors, errors


@pytest.mark.parametrize("width,height", VIEWPORTS)
@pytest.mark.parametrize("theme", ["dark", "light"])
def test_student_checker_resume_and_guest_alert_journeys(live, outbox, monkeypatch, width, height, theme):
    browser, origin = live
    checker._cache.clear()
    posted = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    monkeypatch.setattr(checker, "_fetch", lambda url: {
        "id": 991, "title": "Software Engineer", "first_published": posted, "absolute_url": "https://other.example.test/",
    })
    for i, title in enumerate(("Software Engineer Intern", "software ENGINEER intern", "Intern Program Manager",
                               "Talent Acquisition Intern", "Sales Development Representative Internship")):
        accounts.add_listing(f"student-{i}", title)
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE jobs SET location='Bengaluru',region='India',first_published_at=? WHERE job_hash LIKE 'student-%'",
                     (posted,))
        conn.execute("UPDATE jobs SET location='BENGALURU' WHERE job_hash='student-1'")
    seo.rebuild_seo_snapshot()
    page, errors = accounts.new_page(browser, origin, width=width, height=height)
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("response", lambda res: errors.append((res.url, res.status)) if res.status >= 400 else None)
    page.on("request", lambda req: errors.append(req.url) if urlsplit(req.url).hostname != "localhost" else None)
    page.emulate_media(reduced_motion="reduce")
    if theme == "light":
        page.locator("#themeBtn").click()

    def fit():
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.url

    # India student: aliases, freshness, and a single campus card despite repeated ATS entries.
    page.goto(origin + "/")
    _assert_whole_pills(page)
    page.get_by_role("textbox", name="Search openings").fill("intern Bangalore")
    quick = page.get_by_role("group", name="Quick filters")
    quick.get_by_role("button", name="India", exact=True).click()
    quick.get_by_role("button", name="Fresh ≤3d").click()
    expect(page.locator(".job-card").filter(has_text="Software Engineer Intern").first).to_be_visible()
    fit()
    page.get_by_role("link", name="Intern / New Grad").click()
    expect(page.locator(".job-listing")).to_have_count(1)
    expect(page.locator(".job-listing")).to_contain_text("Bengaluru", ignore_case=True)
    fit()

    # A job aggregator URL never becomes a request; the supported link opens a real receipt.
    page.goto(origin + "/check?url=https%3A%2F%2Fwww.linkedin.com%2Fjobs%2Fview%2F123")
    expect(page.locator(".check-guide a")).to_have_attribute("href", "/companies")
    expect(page.locator(".check-guide")).to_contain_text("click Apply")
    field = page.get_by_label("Job URL")
    field.fill("https://www.linkedin.com/jobs/view/123")
    page.get_by_role("button", name="Check real age").click()
    expect(page.locator(".check-form [role=status]")).to_contain_text("Click Apply")
    expect(page.locator(".check-guide")).to_contain_text("2. If it opens Greenhouse")
    expect(page.locator(".check-guide a")).to_have_attribute("href", "/companies")
    assert page.locator(".check-guide").evaluate("""guide => {
      const link = guide.querySelector('a');
      return link.getBoundingClientRect().top > link.previousElementSibling.getBoundingClientRect().bottom;
    }""")
    field.fill("https://boards.greenhouse.io/stripe/jobs/991?tracking=omit")
    page.get_by_role("button", name="Check real age").click()
    expect(page).to_have_url(origin + "/check/greenhouse/stripe/991")
    expect(page.get_by_role("link", name="Open Official Listing")).to_have_attribute(
        "href", "https://job-boards.greenhouse.io/stripe/jobs/991")
    colors = page.locator(".receipt-stats").evaluate("""grid => {
      const color = node => getComputedStyle(node).color;
      const token = name => {
        const probe = document.createElement('span');
        probe.style.color = `var(--${name})`;
        grid.append(probe);
        const value = color(probe);
        probe.remove();
        return value;
      };
      return {values: [...grid.querySelectorAll('dd')].map(color), fresh: token('green'),
              bad: token('red'), muted: token('muted'), neutral: token('text')};
    }""")
    expect(page.locator(".receipt-stats dd").nth(1)).to_have_text("Unknown")
    expect(page.locator(".receipt-stats dd").nth(2)).to_have_text("1")
    first, updated, age, checked = colors["values"]
    assert first == checked == colors["neutral"]
    assert updated == colors["muted"] != colors["fresh"]
    assert age == colors["fresh"] != colors["bad"]
    expect(page.locator("#receiptTimeline .date-list dd").nth(1)).to_have_text("Unknown")
    assert page.locator("#receiptTimeline .age-track").count() == 0
    fit()

    # Only the local keyword extractor reads the resume; the shared resource is identical.
    page.goto(origin + "/")
    assert page.evaluate("JSON.parse(document.getElementById('skillLexiconData').textContent)") == scout.skill_rules()
    uploads = []
    page.on("request", lambda req: uploads.append(req.post_data or ""))
    page.get_by_role("button", name="Match Resume").click()
    page.locator("#resumeTextarea").fill("LOCAL_ONLY_MARKER Python K8s PostgreSQL")
    page.get_by_role("button", name="Score & Rank Jobs Locally").click()
    expect(page.locator(".readiness")).to_contain_text("skills detected locally")
    assert "kubernetes" in page.evaluate("async () => [...(await import('/static/js/core.js')).S.resumeSkills]")
    assert not any("LOCAL_ONLY_MARKER" in body for body in uploads)
    fit()

    # Guest confirmation requires a deliberate POST; previewing the link sends nothing.
    page.goto(origin + "/internships")
    page.get_by_label("Alert email").fill("student@example.test")
    page.get_by_role("button", name="Alert me free").click()
    expect(page.locator(".alert-form [role=status]")).to_contain_text("Check your email")
    confirmation, _ = outbox.get(timeout=5)
    page.goto(confirmation.splitlines()[1])
    expect(page.get_by_role("button", name="Confirm alert")).to_be_visible()
    assert outbox.empty()
    page.get_by_role("button", name="Confirm alert").click()
    expect(page.locator("h1")).to_have_text("Alert confirmed")
    digest, _ = outbox.get(timeout=5)
    assert outbox.empty() and "intern" in digest.lower() and "Talent Acquisition" not in digest
    fit()
    assert not errors, errors


def _assert_marker(container, expected_fraction):
    track = container.locator(".age-track")
    expect(track).to_be_visible()
    bounds = track.bounding_box()
    dot = track.locator("i").bounding_box()
    assert bounds["height"] == 2
    assert (dot["x"] + dot["width"] / 2 - bounds["x"]) / bounds["width"] == pytest.approx(expected_fraction, abs=.01)


def test_inspector_uses_only_selected_evidence_and_explicit_workspace_tracking(live):
    browser, origin = live
    page, errors = accounts.new_page(browser, origin, width=1366, height=900)
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    accounts.sign_in(page, "inspector")
    accounts.onboard(page, "Inspector")
    page.locator('[data-view="jobs"]').click()
    page.get_by_role("textbox", name="Search openings").fill("engineer")
    expect(page.locator('[data-quick="one_per_company"]')).to_have_attribute("aria-pressed", "false")
    cards = page.locator(".opening-list article")
    panel = page.locator("#inspector")
    selected = cards.nth(2)
    selected.locator(".role-btn").click()
    title = selected.locator(".role-btn").inner_text()
    job_hash = selected.get_attribute("data-job")
    with page.expect_response(f"**/api/me/tracked/{job_hash}") as saved:
        panel.get_by_role("button", name="Save / Track").click()
    assert saved.value.ok and saved.value.request.method == "PUT"
    expect(panel.get_by_text("Tracked ✓")).to_be_visible()
    page.locator("#wsTab").click()
    expect(panel).to_have_count(0)
    page.locator('[data-ws="tab"][data-tab="tracked"]').click()
    tracked = page.locator('.ws article:has([data-wsform="track"])')
    expect(tracked).to_have_count(1)
    expect(tracked).to_contain_text(title)
    expect(tracked.locator("form")).to_have_attribute("data-job", job_hash)

    def invalid_evidence(route):
        response = route.fetch()
        data = response.json()
        data["items"][0].update(first_published_at="2025-02-30", updated_at="2025-03-01",
                                first_seen_at="2025-02-15", url="javascript:alert(1)", title='<em>Role</em>')
        data["items"][1].update(first_published_at="2025-03-01", updated_at="2025-03-01")
        route.fulfill(response=response, json=data)

    page.route("**/api/jobs?**", invalid_evidence)
    page.locator('[data-view="jobs"]').click()
    expect(panel.locator("h3")).to_have_text("<em>Role</em>")
    expect(panel.locator("em, a[data-event=apply], .age-track")).to_have_count(0)
    expect(panel.locator(".date-list dd").first).to_have_text("Unknown")
    expect(panel).not_to_contain_text("2025-02-15")
    cards.nth(1).locator(".role-btn").click()
    expect(panel.locator(".date-list dd").first).to_have_text("2025-03-01")
    expect(panel.locator(".age-track")).to_have_count(0)
    assert not errors, errors


@pytest.mark.parametrize("width,height", [*VIEWPORTS, (1024, 850)])
@pytest.mark.parametrize("theme", ["dark", "light"])
def test_live_xray_inspector_and_receipt(live, outbox, monkeypatch, width, height, theme):
    browser, origin = live
    now = datetime.now(UTC)
    published, updated = [(now - timedelta(days=n)).isoformat() for n in (12, 4)]
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE jobs SET days_open=18, freshness_tier='ACTIVE',date_known=1")
        conn.execute("UPDATE jobs SET days_open=12, first_published_at=?,updated_at=?,salary_text='USD 140k' "
                     "WHERE company_name='Stripe'", (published, updated))
        conn.execute("UPDATE jobs SET days_open=14,first_published_at=NULL,updated_at=NULL,posted_at='',"
                     "date_known=0,freshness_tier='UNKNOWN',salary_text='' WHERE company_name='Databricks'")
    seo.rebuild_seo_snapshot()
    checker._cache.clear()
    monkeypatch.setattr(checker, "_fetch", lambda _: {
        "id": 553, "title": "Engineer", "first_published": (now - timedelta(days=36)).isoformat(),
        "updated_at": (now - timedelta(days=9)).isoformat(),
    })
    page, errors = accounts.new_page(browser, origin, width=width, height=height)
    page.emulate_media(reduced_motion="reduce")
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("response", lambda res: errors.append((res.url, res.status)) if res.status >= 400 else None)
    if theme == "light":
        page.locator("#themeBtn").click()
    assets = {}
    page.route("**/static/**", lambda route: route.continue_())
    page.on("response", lambda res: assets.update({urlsplit(res.url).path: res.status})
            if urlsplit(res.url).path.startswith("/static/") else None)
    page.reload()
    expect(page.locator("html")).to_have_attribute("data-theme", theme)
    cards = page.locator(".opening-list .job-card")
    first, second = cards.nth(0), cards.nth(1)
    expect(first.locator(".comp-btn")).to_have_text("Stripe")
    expect(second.locator(".comp-btn")).to_have_text("Databricks")
    assert {"/static/css/tokens.css", "/static/css/layout.css", "/static/js/bootstrap.js",
            "/static/js/inspector.js", "/static/js/timeline.js"} <= assets.keys()
    assert set(assets.values()) == {200}
    assert page.evaluate("typeof window.S === 'undefined' && typeof window.W === 'undefined'")
    expect(page.locator(".quick-scroll .chip")).to_have_count(7)
    _assert_whole_pills(page)
    accounts.no_horizontal_overflow(page)
    expect(first.locator(".age-meter")).to_be_visible()
    meter = first.locator(".age-meter")
    assert meter.locator("i").bounding_box()["width"] / meter.bounding_box()["width"] == pytest.approx(.656, abs=.01)
    panel = page.locator("#inspector")
    if width < 1024:
        expect(panel).to_be_hidden()
        if width == 390:
            box = first.locator(".apply-link").bounding_box()
            assert box["y"] + box["height"] <= 760
        first.locator(".role-btn").click()
        _assert_marker(page.locator("#sheet"), 2 / 3)
        expect(page.locator("#s-title")).to_have_text(first.locator(".role-btn").inner_text())
        page.keyboard.press("Escape")
        expect(first.locator(".role-btn")).to_be_focused()
    else:
        expect(panel).to_be_visible()
        assert panel.evaluate("el => getComputedStyle(el).position") == "sticky"
        assert first.bounding_box()["width"] / panel.bounding_box()["width"] == pytest.approx(58 / 42, abs=.01)

        def selected(card):
            expect(card).to_have_attribute("aria-current", "true")
            expect(page.locator('.job-card[aria-current="true"]')).to_have_count(1)
            expect(panel.locator("h3")).to_have_text(card.locator(".role-btn").inner_text())
            expect(panel.get_by_role("link", name="Direct Apply")).to_have_attribute("href", card.locator(".apply-link").get_attribute("href"))

        selected(first)
        _assert_marker(panel, 2 / 3)
        expect(panel).to_contain_text("Posted salary: USD 140k")
        second.locator(".role-btn").click()
        selected(second)
        expect(page.locator("#sheet")).to_be_hidden()
        expect(panel.locator(".date-list dd").first).to_have_text("Unknown")
        expect(panel).not_to_contain_text("Posted salary")
        for key, card in (("k", first), ("j", second), ("ArrowUp", first), ("ArrowDown", second)):
            page.keyboard.press(key)
            selected(card)
            expect(card.locator(".role-btn")).to_be_focused()
        first.click(position={"x": 10, "y": 12})
        selected(first)
        page.evaluate("navigator.clipboard.writeText = async text => {window.receipt = text}")
        panel.get_by_role("button", name="Copy X-Ray Receipt").click()
        receipt = page.evaluate("window.receipt")
        assert first.locator(".apply-link").get_attribute("href") in receipt and "Databricks" not in receipt
        assert published[:10] in receipt and "ATS date signals, not proof of fake jobs." in receipt
        panel.get_by_role("button", name="Save / Track").click()
        expect(panel.get_by_role("button", name="Saved locally")).to_be_focused()
        expect(first.get_by_role("button", name="Saved", exact=True)).to_have_attribute("aria-pressed", "true")
        expect(panel.locator(".alert-form strong")).to_have_text("Get fresh ≤72h roles at Stripe")
        panel.get_by_label("Company alert email").press_sequentially("jk@example.test")
        selected(first)
        with page.expect_response("**/api/alerts/subscribe") as subscription:
            panel.get_by_role("button", name="Alert me free").click()
        assert subscription.value.status == 202
        assert subscription.value.request.post_data_json["scope_value"] == "Stripe"
        expect(panel.locator("[role=status]")).to_contain_text("Check your email to confirm")
        confirmation, _ = outbox.get(timeout=5)
        assert outbox.empty() and "/alerts/confirm/" in confirmation
        page.keyboard.press("/")
        expect(page.locator("#searchInput")).to_be_focused()
        page.locator("#searchInput").fill("no-such-listing")
        expect(page.locator("#main")).to_contain_text("No roles match")
        expect(panel).to_have_count(0)
    page.goto(origin + "/check/greenhouse/stripe/553")
    _assert_marker(page.locator("#receiptTimeline"), .75)
    expect(page.locator(".listing-timeline")).to_contain_text("Refresh +27d")
    expect(page.locator(".receipt-stats .stat-refreshed dd")).to_have_text("36")
    expect(page.get_by_role("link", name="Open Official Listing")).to_have_attribute(
        "href", "https://job-boards.greenhouse.io/stripe/jobs/553")
    accounts.no_horizontal_overflow(page)
    assert not errors, errors


@pytest.mark.parametrize("width,height", [(390, 844), (1366, 900)])
def test_policy_navigation_and_contacts(live, width, height, monkeypatch):
    browser, origin = live
    monkeypatch.setenv("SAAS_SUPPORT_EMAIL", "support+privacy@example.test")
    page, errors = accounts.new_page(browser, origin, width=width, height=height)
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    expect(page.locator(".apply-link").first).to_be_visible()
    if width == 390:
        box = page.locator(".apply-link").first.bounding_box()
        print("Guest Apply bottom", box["y"] + box["height"])
        assert box["y"] + box["height"] <= 760
    page.locator("footer").get_by_role("link", name="Support & Corrections").click()
    expect(page).to_have_url(origin + "/terms#employer-policy")
    expect(page.locator("#employer-policy")).to_be_in_viewport()
    for label, path in (("Privacy", "/privacy"), ("Refunds", "/terms#refunds"),
                        ("Employer Corrections", "/terms#employer-policy")):
        page.locator("footer").get_by_role("link", name=label, exact=True).click()
        expect(page).to_have_url(origin + path)
        if "#" in path:
            expect(page.locator("#" + path.split("#")[1])).to_be_in_viewport()
        else:
            expect(page.locator("table")).to_contain_text("UAE North")
        expect(page.locator("footer").get_by_role("link", name="Contact")).to_have_attribute(
            "href", "mailto:support+privacy@example.test")
        accounts.no_horizontal_overflow(page)
        page.locator("#themeBtn").click()
        accounts.no_horizontal_overflow(page)
    assert not errors, errors


@pytest.mark.parametrize("width,height", [(390, 844), (1366, 900)])
def test_company_dates_and_free_alert_jump_are_not_delivery_counts(live, outbox, monkeypatch, width, height):
    from jobos import live_index
    from jobos.saas import alerts

    bank = dict(name="Synthetic Bank", slug="samplebank", ats_type="workday", truncated=True,
                url="https://samplebank.wd5.myworkdayjobs.com/wday/cxs/samplebank/Jobs/jobs")
    labs = dict(name="Synthetic Labs", slug="samplelabs", ats_type="greenhouse",
                url="https://boards-api.greenhouse.io/v1/boards/samplelabs/jobs")
    partial = dict(name="Synthetic Partial", slug="samplepartial", ats_type="smartrecruiters", truncated=True,
                   url="https://api.smartrecruiters.com/v1/companies/samplepartial/postings")
    relative = dict(name="Synthetic Relative", slug="samplerelative", ats_type="workday",
                    url="https://samplerelative.wd5.myworkdayjobs.com/wday/cxs/samplerelative/Jobs/jobs")
    live_index.ensure_catalog_companies([bank, labs, partial, relative])
    now = datetime.now(UTC)
    seen = now - timedelta(days=1)
    labels = [("Posted Today", 0)] * 64 + [("Posted Yesterday", 1)] * 3 + [("Posted 3 Days Ago", 3)] * 10
    roles = [dict(title=f"Software Engineer {i}", url=f"https://jobs.example.test/bank/{i}",
                  first_published_at="", posted_at=label, age_days_fallback=age)
             for i, (label, age) in enumerate(labels)]
    with monkeypatch.context() as clock:
        clock.setattr(live_index, "utc_now", lambda: seen.strftime("%Y-%m-%dT%H:%M:%SZ"))
        live_index._persist_batch_results([(bank, roles, True)])
    # Nine of the 16 fresh roles are 84 hours old: still three whole days, but outside the email window.
    ages = [1] * 7 + [3.5] * 9 + [10] * 86 + [120] * 335
    dated = [dict(title=f"Software Engineer {i}", url=f"https://jobs.example.test/labs/{i}",
                  first_published_at=(now - timedelta(days=age)).isoformat()) for i, age in enumerate(ages)]
    live_index._persist_batch_results([(bank, [], False), (labs, dated, True), (partial, dated[:16], True),
                                       (relative, roles[:61], True)])
    seo.rebuild_seo_snapshot()
    assert [j["company_name"] for j in alerts._fresh_jobs() if j["company_name"].startswith("Synthetic ")] == [labs["name"]] * 7

    browser, origin = live
    page, errors = accounts.new_page(browser, origin, width=width, height=height)
    subscriptions = []
    page.on("request", lambda req: subscriptions.append(req.method) if "/api/alerts/" in req.url else None)
    page.goto(origin + "/ghost-index")
    for name, status in ((bank["name"], "Check failed"), (partial["name"], "Partial feed"),
                         (relative["name"], "No publication dates"), (labs["name"], "F")):
        row = page.locator(".ghost-tbl tbody tr").filter(has_text=name)
        expect(row.locator(".grade-pill")).to_have_text(status)
    page.evaluate("navigator.clipboard.writeText = async text => { window.report = text; }")
    page.get_by_role("button", name="Copy Shareable Ghost Report").click()
    report = page.evaluate("window.report")
    assert "A+" not in report and "Synthetic Relative** (No publication dates)" in report
    accounts.no_horizontal_overflow(page)
    page.goto(origin + "/companies/synthetic-relative")
    expect(page.locator(".source-meta")).to_contain_text("No publication dates")
    expect(page.locator(".alert-form")).to_have_count(0)
    published = [dict(job, posted_at=now.date().isoformat(), first_published_at=now.date().isoformat())
                 for job in roles[:61]]
    live_index._persist_batch_results([(relative, published, True)])
    seo.rebuild_seo_snapshot()
    page.reload()
    expect(page.locator(".source-meta")).to_contain_text("Date grade A+")
    page.goto(origin + "/ghost-index")
    expect(page.locator(".ghost-tbl tbody tr").filter(has_text=relative["name"]).locator(".grade-pill")).to_have_text("A+")
    page.goto(origin + "/companies/synthetic-bank")
    expect(page.locator(".source-meta")).to_contain_text("Check failed")
    expect(page.locator(".split-note")).to_contain_text("Partial feed")
    expect(page.locator(".job-listing")).to_have_count(50)
    expect(page.locator(".job-listing").first).to_contain_text(f"“Today” on {seen:%Y-%m-%d %H:%M} UTC")
    expect(page.locator("main")).not_to_contain_text("A+")
    expect(page.locator(".alert-form")).to_have_count(0)
    accounts.no_horizontal_overflow(page)
    page.get_by_role("link", name="Search & filter").click()
    expect(page.locator(".job-card").first).to_contain_text(f"Last seen · {seen:%Y-%m-%d}")
    expect(page.locator(".job-card").first).not_to_contain_text("FRESH · 0d")
    expect(page.locator("#inspector .alert-form")).to_have_count(0)

    live_index._persist_batch_results([({**bank, "_skipped": True}, [], False)])
    seo.rebuild_seo_snapshot()
    page.reload()
    expect(page.locator(".job-card").first).to_contain_text("Check skipped")
    expect(page.locator(".job-card").first).not_to_contain_text("Direct Apply")
    page.goto(origin + "/companies/synthetic-bank")
    expect(page.locator(".source-meta")).to_contain_text("Check skipped")
    expect(page.locator(".job-listing").first).to_contain_text("Source check skipped during cooldown")
    expect(page.locator("main")).not_to_contain_text("Check failed")
    accounts.no_horizontal_overflow(page)

    page.goto(origin + "/companies/synthetic-partial")
    expect(page.locator(".source-meta")).to_contain_text("Partial feed")
    expect(page.locator(".job-listing").first).to_contain_text("First published")
    expect(page.locator("main")).to_contain_text("isn’t verified for email right now")
    expect(page.locator(".alert-form")).to_have_count(0)

    page.goto(origin + "/companies/synthetic-labs")
    expect(page.locator(".source-meta")).to_contain_text("Date grade F")
    expect(page.locator(".split-note")).to_contain_text("335 of 437")
    expect(page.locator(".stats")).to_contain_text("76.7%")
    expect(page.locator(".job-listing .date-evidence")).to_have_count(50)
    expect(page.locator(".job-listing").first).to_contain_text("First published")
    jump = page.get_by_role("link", name="Free email alerts")
    for w, h in ([(320, 568), (360, 800), (width, height)] if width == 390 else [(width, height)]):
        page.set_viewport_size({"width": w, "height": h})
        expect(jump).to_be_in_viewport(ratio=1)
        assert jump.bounding_box()["height"] >= 44
        accounts.no_horizontal_overflow(page)
    jump.click()
    form = page.locator("#company-alerts .alert-form")
    expect(form).to_have_attribute("data-value", labs["name"])
    expect(form).to_contain_text("72 hours")
    expect(form).to_contain_text("Confirm by email")
    expect(form.get_by_role("button", name="Alert me free")).to_be_in_viewport()
    accounts.no_horizontal_overflow(page)
    with page.expect_response("**/api/jobs?**") as recent:
        page.get_by_role("link", name="View 16 fresh roles").click()
    assert recent.value.json()["total"] == 16
    expect(page.locator("#main .job-card")).to_have_count(16)
    expect(page.locator("#activeCriteria")).to_contain_text("Synthetic Labs")
    page.goto(origin + "/companies/synthetic-labs")
    with page.expect_response("**/api/jobs?**") as broader:
        page.get_by_role("link", name="Search & filter").click()
    assert broader.value.json()["total"] == 102
    expect(page.locator("#resultMeta")).to_contain_text("102 matching roles")
    assert not subscriptions and outbox.empty() and not errors


@pytest.mark.parametrize("width", [390, 1366])
def test_week_link_and_display_only_location_placeholders(live, width):
    from jobos import live_index

    board = next(b for b in live_index.load_public_catalog() if b["name"] == "Okta")
    now = datetime.now(UTC)
    locations = ["BLANK,BLANK,Multiple Locations", "Blankenberge, Belgium", "BLANK, BLANK",
                 "Blank Street, London", "BLANK, Austin, BLANK, TX"] + ["London"] * 6
    roles = [dict(title=f"Engineer {i:02}", location=place, url=f"https://jobs.example.test/week/{i}",
                  first_published_at=(now - timedelta(days=4 + i % 4)).isoformat()) for i, place in enumerate(locations)]
    live_index._persist_batch_results([(board, roles, True)])
    snapshot = seo.rebuild_seo_snapshot()
    assert sorted(j.location for j in snapshot.companies["okta"].jobs) == sorted(locations)
    browser, origin = live
    page, errors = accounts.new_page(browser, origin, width=width, height=844)
    page.goto(origin + "/companies/okta")
    expected = ["Multiple Locations", "Blankenberge, Belgium", "Location not listed", "Blank Street, London", "Austin, TX"]
    for selector in (".job-listing", ".job-card"):
        cards = page.locator(selector)
        expect(cards).to_have_count(11)
        for i, place in enumerate(expected):
            card = cards.filter(has_text=f"Engineer {i:02}")
            expect(card).to_contain_text(place)
            expect(card).not_to_contain_text("BLANK")
        accounts.no_horizontal_overflow(page)
        if selector == ".job-listing":
            page.get_by_role("link", name="View 11 roles ≤7d").click()
    expect(cards.filter(has_text="ACTIVE")).to_have_count(11)
    assert "freshness=7d" in page.url
    cards.filter(has_text="Engineer 00").get_by_role("button", name="Date evidence").click()
    expect(page.locator("#s-sub")).to_have_text("Okta · Multiple Locations")
    assert not errors


@pytest.mark.parametrize("width,height", [(390, 844), (1366, 900)])
@pytest.mark.parametrize("theme", ["dark", "light"])
def test_company_to_workspace_handoff(live, width, height, theme):
    browser, origin = live
    page, errors = accounts.new_page(browser, origin, width=width, height=height)
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("response", lambda response: errors.append(response.status) if response.status >= 400 else None)
    page.on("request", lambda req: errors.append(req.url) if urlsplit(req.url).hostname not in {"localhost", "127.0.0.1"} else None)
    page.emulate_media(color_scheme="light", reduced_motion="reduce")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    if theme == "light":
        page.locator("#themeBtn").click()
    for path in ("/", "/report", "/ghost-index", "/companies", "/jobs", "/privacy", "/terms"):
        page.goto(origin + path)
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        if path == "/":
            page.locator("#toolbox > summary").click()
            expect(page.locator("header").get_by_role("link", name="Report")).to_have_attribute("href", "/report")
            page.keyboard.press("Escape")
            expect(page.locator("#heroStrip h1")).to_have_text("New job or just an update?")
            expect(page.locator(".index-context")).to_contain_text("ATS feeds")
            expect(page.locator("#main .apply-link").first).to_be_visible()
            if width == 390:
                box = page.locator("#main .apply-link").first.bounding_box()
                print("Guest Apply bottom", theme, box["y"] + box["height"])
                assert box["y"] + box["height"] <= 760
        elif path == "/report":
            expect(page.get_by_role("heading", level=1)).to_have_text("2026 Tech ATS Listing-Age Report")
            expect(page.locator(".study-kpis .stat")).to_have_count(4)
            expect(page.locator(".platforms tbody tr")).to_have_count(5)
            expect(page.locator(".study-distribution")).to_contain_text("Refreshed ≤45d")
            expect(page.locator(".share-bar a[download]")).to_have_count(2)
            expect(page.locator("header a[aria-current]")).to_have_text("Insights")
        elif path == "/ghost-index":
            expect(page.get_by_label("Minimum open roles")).to_have_value("10")
        elif path in ("/companies", "/jobs"):
            expect(page.locator(".directory .monogram").first).to_be_visible()
            expect(page.locator(".directory .stack").first).to_be_visible()
        accounts.no_horizontal_overflow(page)
    for path, selector in (("/pricing", "#actions a"), ("/jobs/india", ".cta a"), ("/companies/stripe", ".cta a")):
        page.goto(origin + path)
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        accounts.no_horizontal_overflow(page)
        action = page.locator(selector).first
        expect(action).to_be_visible()
        box = action.bounding_box()
        assert box["height"] >= 44 and box["y"] + box["height"] <= height
        if path == "/pricing":
            expect(page.locator("#notice")).to_contain_text("Pro billing coming soon")
            expect(page.locator(".preview")).to_contain_text("10 Scouts and 500 tracked roles")
            expect(page.locator(".pro .badge")).to_have_text("Coming soon")
            expect(page.locator("#actions button")).to_have_count(0)
            expect(action).to_have_attribute("href", "/auth/login?next=/?workspace=scouts")
        else:
            if path.startswith("/companies/"):
                expect(page.locator(".split-note")).to_contain_text("open >45d")
                expect(page.locator(".split-note")).to_contain_text("refreshed at ≤45d")
                expect(page.get_by_role("link", name="Share Card (PNG)")).to_have_attribute("href", path + "/card.png")
            expect(page.locator(".stats .stat")).to_have_count(4)
            expect(page.locator(".stack")).to_be_visible()
            expect(page.locator(".source-meta")).to_contain_text("Date grade")
            apply = page.locator(".job-listing .apply-link").first
            expect(apply).to_have_attribute("target", "_blank")
            expect(apply).to_have_attribute("rel", "noopener noreferrer nofollow")
            assert apply.bounding_box()["height"] >= 44
    page.locator(".cta a").first.click()
    expect(page.locator("#resultMeta")).to_contain_text("at Stripe")
    page.go_back()
    expect(page).to_have_url(origin + "/companies/stripe")
    page.get_by_text("Watch Stripe in Career Scout").click()
    expect(page.get_by_label("Required phrases")).to_have_value("Stripe")
    assert page.evaluate("localStorage.getItem('ghostless_scout_v1')") is None
    page.get_by_role("button", name="Back to openings").click()
    page.get_by_role("button", name="Career scout").click()
    expect(page.get_by_label("Required phrases")).to_have_value("Stripe")
    page.get_by_role("button", name="Save goal").click()
    watch = page.get_by_role("button", name="Sign in to watch in your inbox")
    expect(watch).to_be_visible()
    assert watch.bounding_box()["y"] < page.locator(".job-card").first.bounding_box()["y"]
    watch.click()
    page.get_by_label("Test user ID").fill("visitor")
    page.get_by_role("button", name="Continue").click()
    accounts.onboard(page, "Visitor")
    expect(page.get_by_label("Required phrases")).to_have_value("")
    page.get_by_role("button", name="Fill form from this browser").click()
    expect(page.get_by_label("Required phrases")).to_have_value("stripe")
    with RUNTIME.db.read_tx() as tx:
        assert not tx.one("SELECT * FROM scouts")
    page.get_by_role("button", name="Save scout & set baseline", exact=True).click()
    expect(page.locator(".ws-badge")).to_contain_text("Watching")
    page.locator('[data-view="jobs"]').click()
    page.goto(origin + "/")
    expect(page.locator("#wsTab")).to_be_visible()
    expect(page.locator(".apply-link").first).to_be_visible()
    accounts.no_horizontal_overflow(page)
    if width == 390:
        box = page.locator(".apply-link").first.bounding_box()
        print("Apply bottom", theme, box["y"] + box["height"])
        assert box["y"] + box["height"] <= 760
    page.goto(origin + "/ghost-index")
    page.get_by_label("Minimum open roles").select_option("1")
    page.locator(".ghost-tbl tr").filter(has_text="Stripe").get_by_role("button", name="Fresh roles").click()
    expect(page.locator("#activeCriteria")).to_contain_text("Recent (0-3d)")
    assert not errors, errors


@pytest.mark.parametrize("width", [390, 1366])
def test_ghost_index_spotlights_and_fresh_actions(live, width):
    browser, origin = live
    for company in ("Stripe", "Databricks", "Confluent"):
        for i in range(10):
            accounts.add_listing(f"{company}-{i}", f"Engineer {i}", company=company)
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE jobs SET days_open=65, freshness_tier='GHOST' WHERE company_name='Databricks'")
        conn.execute("UPDATE jobs SET days_open=6, freshness_tier='ACTIVE' WHERE company_name='Confluent'")
        conn.execute("UPDATE jobs SET days_open=2, repost_count=1 WHERE job_hash='Confluent-0'")
    seo.rebuild_seo_snapshot()
    page, errors = accounts.new_page(browser, origin, width=width)
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("request", lambda req: errors.append(req.url) if urlsplit(req.url).hostname != "localhost" else None)
    page.locator("#toolbox > summary").click()
    page.locator("header").get_by_role("link", name="Report").click()
    expect(page.locator(".recent li a").first).to_have_attribute("href", "/companies/stripe")
    expect(page.locator(".oldest li a").first).to_have_attribute("href", "/companies/databricks")
    accounts.no_horizontal_overflow(page)
    page.locator("#themeBtn").click()
    accounts.no_horizontal_overflow(page)
    page.evaluate("() => { navigator.clipboard.writeText = async text => { window.copied = text; }; }")
    page.get_by_role("button", name="Copy Report Summary").click()
    expect(page.get_by_role("button", name="Copied!")).to_be_visible()
    assert page.evaluate("window.copied").endswith("/report")
    with page.expect_download() as png:
        page.get_by_role("link", name="Download Report Card (PNG)").click()
    assert png.value.path().read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    page.locator(".oldest li a").first.click()
    page.evaluate("() => { navigator.clipboard.writeText = async () => { throw Error('Clipboard blocked'); }; }")
    page.get_by_role("button", name="Copy summary").click()
    summary = page.get_by_label("Copy this summary manually")
    expect(summary).to_be_focused()
    assert "12 (100.0%) open >45d" in summary.input_value() and summary.input_value().endswith("/companies/databricks")
    accounts.no_horizontal_overflow(page)
    page.goto(origin + "/ghost-index")
    expect(page.locator(".flag-split")).to_contain_text("Open >45d 12")
    expect(page.locator(".flag-split")).to_contain_text("Refreshed ≤45d 0")
    expect(page.locator(".spotlight.fresh a").first).to_have_attribute("href", "/companies/stripe")
    expect(page.locator(".spotlight.older a").first).to_have_attribute("href", "/companies/databricks")
    rows = page.locator(".ghost-tbl tbody tr")
    expect(rows).to_have_count(3)
    expect(rows.filter(has_text="Databricks").get_by_role("button", name="Fresh roles")).to_have_count(0)
    accounts.no_horizontal_overflow(page)
    page.locator("#themeBtn").click()
    accounts.no_horizontal_overflow(page)
    rows.filter(has_text="Confluent").get_by_role("button", name="Roles ≤7d").click()
    expect(page.locator("#activeCriteria")).to_contain_text("Fresh ≤7d")
    expect(page.locator(".job-card").nth(9)).to_be_visible()
    assert not errors, errors


def test_guest_employer_links_count_each_activation_once(live, monkeypatch):
    browser, origin = live
    accounts.add_listing("321", "Software Engineer Intern")
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE jobs SET region='India',location='Bengaluru' WHERE job_hash='321'")
    seo.rebuild_seo_snapshot()
    monkeypatch.setattr(checker, "_fetch", lambda url: {"id": 321, "title": "Software Engineer Intern"})
    # Default Playwright user agents are intentionally excluded by the bot filter.
    context = browser.new_context(user_agent="Mozilla/5.0 Chrome/130.0.0.0 Safari/537.36")
    events = []

    def isolate(route):
        if not route.request.url.startswith(origin + "/"):
            return route.fulfill(content_type="text/html", body="<h1>Employer fixture</h1>")
        if route.request.url == origin + "/api/events":
            events.append(route.request.post_data_json)
            assert "cookie" not in route.request.all_headers() and "referer" not in route.request.headers
        route.continue_()

    context.route("**/*", isolate)
    page = context.new_page()
    expected = []
    for path, surface in (("/", "openings"), ("/companies/stripe", "company_page"), ("/jobs/india", "unknown"),
                          ("/internships", "internships"), ("/check/greenhouse/stripe/321", "check")):
        page.goto(origin + path)
        link = page.get_by_role("link", name="Open Official Listing" if surface == "check" else "Direct Apply").first
        expect(link).to_have_attribute("target", "_blank")
        href = link.get_attribute("href")
        link.click(button="right")
        page.keyboard.press("Escape")
        for action in ("left", "Enter", "middle"):
            with page.expect_response(origin + "/api/events", timeout=3000) as event, context.expect_page() as opened:
                if action == "Enter":
                    link.press("Enter")
                else:
                    link.click(button=action)
            expect(opened.value).to_have_url(href)
            expect(opened.value.locator("h1")).to_have_text("Employer fixture")
            opened.value.close()
            assert event.value.json()["counted"]
            expected.append({"event": "apply", "surface": surface})
            assert events == expected
    analytics.buffer.flush()
    assert analytics.query_admin_metrics(RUNTIME.db)["summary"]["direct_apply_clicks"] == len(expected)
    assert RUNTIME.event_totals()["applies"] == len(expected)
    context.close()


@pytest.mark.parametrize("javascript", [False, True])
def test_guest_listing_opens_without_telemetry(live, javascript):
    browser, origin = live
    context = browser.new_context(java_script_enabled=javascript)
    context.route("https://**/*", lambda route: route.fulfill(content_type="text/html", body="<h1>Employer fixture</h1>"))
    context.route("**/api/events", lambda route: route.abort())
    page = context.new_page()
    page.goto(origin + "/companies/stripe")
    link = page.get_by_role("link", name="Direct Apply").first
    with context.expect_page() as opened:
        link.press("Enter")
    expect(opened.value.locator("h1")).to_have_text("Employer fixture")
    expect(page).to_have_url(origin + "/companies/stripe")
    context.close()


def test_study_works_without_javascript(live):
    browser, origin = live
    page = browser.new_page(java_script_enabled=False, viewport={"width": 390, "height": 844})
    page.goto(origin + "/report")
    expect(page.locator("h1")).to_have_text("2026 Tech ATS Listing-Age Report")
    expect(page.locator(".study-lead")).to_contain_text("14 active roles")
    expect(page.get_by_role("link", name="Download Full CSV")).to_have_attribute("href", "/api/ghost-index.csv")
    expect(page.locator("button[data-copy-summary]:visible")).to_have_count(0)
    expect(page.locator("#methodology")).to_contain_text("evergreen")
    accounts.no_horizontal_overflow(page)
    assert not page.context.cookies()


@pytest.mark.parametrize("width,height", [(390, 844), (1366, 900)])
def test_url_receipt_guest_alert_and_radar(live, outbox, monkeypatch, width, height):
    browser, origin = live
    posted = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    checker._cache.clear()
    monkeypatch.setattr(checker, "_fetch", lambda url: {"id": 42, "title": "Software Engineer Intern", "first_published": posted})
    accounts.add_listing("student-42", "Software Engineer Intern")
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE jobs SET url='https://boards.greenhouse.io/stripe/jobs/42' WHERE job_hash='student-42'")
    seo.rebuild_seo_snapshot()
    page, errors = accounts.new_page(browser, origin, width=width, height=height)
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("request", lambda req: errors.append(req.url) if urlsplit(req.url).hostname != "localhost" else None)
    page.get_by_label("Search openings").fill("https://boards.greenhouse.io/stripe/jobs/42")
    page.get_by_role("button", name="Check age").click()
    expect(page).to_have_url(origin + "/check/greenhouse/stripe/42")
    expect(page.locator("h2")).to_contain_text("FRESH")
    accounts.no_horizontal_overflow(page)
    page.get_by_label("Alert email").fill("student@example.test")
    page.get_by_role("button", name="Alert me free").click()
    expect(page.locator(".alert-form [role=status]")).to_contain_text("Check your email")
    confirmation, _ = outbox.get(timeout=5)
    page.goto(confirmation.splitlines()[1])
    expect(page.locator("h1")).to_have_text("Confirm alert")
    assert outbox.empty()
    page.get_by_role("button", name="Confirm alert").click()
    expect(page.locator("h1")).to_have_text("Alert confirmed")
    digest, unsubscribe = outbox.get(timeout=5)
    assert outbox.empty() and "Software Engineer Intern" in digest
    page.goto(unsubscribe)
    page.get_by_role("button", name="Unsubscribe").click()
    expect(page.locator("h1")).to_have_text("Unsubscribed")
    page.goto(origin + "/")
    page.get_by_role("link", name="Intern / New Grad").click()
    expect(page).to_have_url(origin + "/internships")
    expect(page.locator(".job-listing").first).to_contain_text("Software Engineer Intern")
    page.get_by_text("Embed live badge").click()
    page.evaluate("() => { navigator.clipboard.writeText = async text => { window.copied = text; }; }")
    page.get_by_role("button", name="Copy Markdown").click()
    expect(page.get_by_role("button", name="Copied!")).to_be_visible()
    assert origin + "/internships/badge.svg" in page.evaluate("window.copied")
    accounts.no_horizontal_overflow(page)
    page.locator("#themeBtn").click()
    accounts.no_horizontal_overflow(page)
    page.get_by_role("link", name="Match Resume").click()
    expect(page.get_by_label("Close drawer")).to_be_visible()
    page.keyboard.press("Escape")
    page.get_by_role("textbox", name="Search openings").fill("intern")
    card = page.locator(".job-card").filter(has_text="Software Engineer Intern")
    card.get_by_role("button", name="Date evidence").click()
    page.get_by_role("button", name="Receipt Card").click()
    expect(page).to_have_url(origin + "/check/greenhouse/stripe/42")
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    accounts.no_horizontal_overflow(page)
    assert not errors, errors


def test_untrusted_listing_text_is_inert_and_checkout_wall_is_actionable(live, monkeypatch):
    browser, origin = live
    page, errors = accounts.new_page(browser, origin, width=390, height=844)
    title = 'SWE " onclick="window.__xss=1'

    def listing(route):
        response = route.fetch()
        body = response.json()
        body["items"][0].update(title=title, url="javascript:alert(1)", company_name='Test "<Employer> & Co')
        route.fulfill(response=response, json=body)

    page.route("**/api/jobs?**", listing)
    page.reload()
    card = page.locator(".job-card").first
    expect(card.locator(".role-btn")).to_have_text(title)
    expect(card.locator(".apply-link")).to_have_count(0)
    card.locator(".role-btn").click()
    expect(page.locator("#s-title")).to_have_text(title)
    assert page.evaluate("window.__xss === undefined")
    assert not page.locator('[href^="javascript:"]').count()
    page.keyboard.press("Escape")
    monkeypatch.setattr(RUNTIME.db, "billing", billing.Config(True, "stripe", "sk_test_demo", "whsec_demo", "price_demo"))
    accounts.sign_in(page, "buyer")
    accounts.onboard(page, "Buyer")
    page.locator('[data-view="jobs"]').click()
    page.route("**/api/me/tracked/*", lambda route: route.fulfill(status=429, json={"detail": "50 roles reached."}))
    card.locator(".job-more summary").click()
    card.get_by_role("button", name="Track in workspace").click()
    expect(card.get_by_role("link", name="View Pro")).to_have_attribute("href", "/pricing")
    page.locator("#accountBtn").click()
    monkeypatch.setattr(billing, "_start", lambda *args: ("https://checkout.example.test/pay", None))
    page.route("https://checkout.example.test/**", lambda route: route.fulfill(body="Provider checkout"))
    page.get_by_role("button", name="Upgrade to Pro").click()
    expect(page).to_have_url("https://checkout.example.test/pay")
    assert not errors, errors
