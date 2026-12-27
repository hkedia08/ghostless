"""Browser-only application tracking, using the isolated in-process guest fixture."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest

import test_saved_searches as guest

browser_app = guest.browser_app
expect = guest.playwright.expect
TRACKER = "https://ghostless.test/#tracker"


def role(number, status="SAVED", title="Platform engineer"):
    return {
        "status": status,
        "job": {
            "job_hash": str(number), "company_name": "Example", "title": title,
            "url": f"https://job-boards.greenhouse.io/Example/jobs/{number}", "ats_type": "greenhouse",
        },
    }


def stored(page):
    return json.loads(page.evaluate("key => localStorage.getItem(key)", guest.TRACKER_KEY))


def seed(page, entries):
    page.goto(TRACKER)
    page.evaluate("([k, v]) => localStorage.setItem(k, JSON.stringify(v))", [guest.TRACKER_KEY, entries])
    page.reload()
    expect(page.locator("#importChrome")).to_be_visible()
    assert stored(page) == entries


def row(page, number):
    return page.locator(f'#main article[data-job="{number}"]')


def edit(page, number):
    row(page, number).get_by_role("button", name="Notes & details").click()
    return page.locator("#trackerEditor")


def save(editor):
    editor.get_by_role("button", name="Save details").click()
    expect(editor).to_be_hidden()


@pytest.mark.parametrize("browser_app", ["demo"], indirect=True)
def test_demo_tracker_deep_link_never_offers_guest_import_without_metrics(browser_app):
    page, _ = browser_app
    page.route("**/api/stats/live**", lambda route: route.fulfill(status=503))
    page.goto(TRACKER)
    expect(page.locator('[data-tracker-tab="SAVED"]')).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#importChrome, .tracker-toolbar")).to_have_count(0)


def test_skip_to_results_preserves_tracker_on_reload(browser_app):
    page, _ = browser_app
    seed(page, {"1": role(1)})
    page.get_by_role("link", name="Skip to results").press("Enter")
    expect(page.locator("#main")).to_be_focused()
    expect(page).to_have_url(TRACKER)
    page.reload()
    expect(row(page, 1).get_by_role("combobox")).to_have_value("SAVED")
    expect(page.locator("#navTracker")).to_have_attribute("aria-current", "page")


@pytest.mark.parametrize("browser_app", ["demo"], indirect=True)
def test_failed_status_patch_does_not_claim_applied(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    card = page.locator("#main .job-card").first
    card.locator(".job-more > summary").click()
    done = card.get_by_role("button", name="Done", exact=True)
    page.route("**/api/jobs/*/status", lambda route: route.fulfill(status=503, json={"detail": "Unavailable"}))
    with page.expect_response("**/api/jobs/*/status") as failed:
        done.click()
    assert failed.value.request.method == "PATCH" and failed.value.request.post_data_json == {"status": "APPLIED"}
    expect(page.locator("#toast")).to_contain_text("Could not confirm the status change")
    expect(done).to_be_enabled()
    expect(card.get_by_role("button", name="Applied", exact=True)).to_have_count(0)


@pytest.mark.parametrize("browser_app", ["demo"], indirect=True)
def test_server_tracker_pages_all_saved_roles_and_resets_on_tab_change(browser_app):
    page, _ = browser_app
    saved = [{**role(i, title=f"Role {i}")["job"], "status": "SAVED"} for i in range(1, 102)]
    visits = []

    def tracked(route):
        query = parse_qs(urlsplit(route.request.url).query)
        status = query["status"][0]
        number, size = int(query.get("page", ["1"])[0]), int(query["page_size"][0])
        visits.append((status, number))
        items = saved if status == "SAVED" else []
        route.fulfill(json={
            "items": items[(number - 1) * size:number * size],
            "total": len(items), "page": number, "page_size": size, "mode": "demo",
        })

    page.route("**/api/jobs?**", tracked)
    page.goto(TRACKER)
    expect(page.locator("#resultMeta")).to_contain_text("101 saved")
    expect(page.locator("#main .job-card")).to_have_count(100)
    page.get_by_role("button", name="Next", exact=True).click()
    expect(row(page, 101)).to_be_visible()
    expect(page.locator(".pager")).to_contain_text("Page 2 of 2")
    page.get_by_role("button", name="Applied", exact=True).click()
    expect(page.locator("#main")).to_contain_text("No applied roles yet")
    page.locator('[data-tracker-tab="SAVED"]').click()
    expect(row(page, 1)).to_be_visible()
    assert visits == [("SAVED", 1), ("SAVED", 2), ("APPLIED", 1), ("SAVED", 1)]

    def remove_last(route):
        saved.pop()
        route.fulfill(json={"ok": True, "job_hash": "101", "status": "NEW"})

    page.route("**/api/jobs/101/status", remove_last)
    page.get_by_role("button", name="Next", exact=True).click()
    row(page, 101).get_by_role("button", name="Saved", exact=True).click()
    expect(page.locator("#resultMeta")).to_contain_text("100 saved")
    expect(row(page, 1)).to_be_visible()
    expect(page.locator(".pager")).to_have_count(0)


@pytest.mark.parametrize("browser_app", ["touch"], indirect=True)
def test_mobile_evidence_save_and_notes_after_another_tab_removes_applied(browser_app):
    page, _ = browser_app
    page.set_viewport_size({"width": 390, "height": 844})
    guest.open_app(page)
    key = page.locator(".opening-list .job-card").first.get_attribute("data-job")
    card = row(page, key)
    card.locator(".job-more > summary").tap()
    card.get_by_role("button", name="Done", exact=True).tap()
    expect(card.get_by_role("button", name="Applied · View in Tracker")).to_be_visible()

    other = page.context.new_page()
    other.goto(TRACKER)
    row(other, key).locator(".job-more > summary").click()
    row(other, key).get_by_role("button", name="Remove from Tracker").click()
    expect(page.locator("#cnt-tracker")).to_have_text("0")
    evidence = card.get_by_role("button", name="Date evidence")
    evidence.tap()
    page.get_by_role("button", name="Save to Tracker").tap()
    expect(page.locator("#sheetSave")).to_have_attribute("aria-pressed", "true")
    page.locator("#jobNotes").fill("PRIVATE_RESTORED_NOTE")
    expect(page.locator("#jobNotesStatus")).to_have_text("Note saved.")
    page.keyboard.press("Escape")
    expect(evidence).to_be_focused()
    expect(card.locator("[data-action=save]")).to_have_attribute("aria-pressed", "true")
    expect(card.locator("[data-set-status=APPLIED]")).to_have_count(1)
    entry = stored(page)[key]
    assert entry["status"] == "SAVED" and entry["notes"] == "PRIVATE_RESTORED_NOTE"


@pytest.mark.parametrize("width", [320, 1280])
def test_guest_keyboard_journey_survives_outcome_and_reload(browser_app, width):
    page, _ = browser_app
    page.set_viewport_size({"width": width, "height": 850})
    guest.open_app(page)
    card = page.locator(".opening-list .job-card").first
    key = card.get_attribute("data-job")
    card.get_by_role("button", name="Save", exact=True).click()
    expect(page.locator("#cnt-tracker")).to_have_text("1")
    page.locator("#navTracker").click()
    writes = []
    page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
    item = row(page, key)
    advance = item.locator("[data-action=advance]")
    status = item.get_by_role("combobox")
    advance.focus()
    for stage in ("APPLIED", "INTERVIEWING", "OFFER", "ACCEPTED"):
        expect(advance).to_be_focused()
        advance.press("Enter")
        expect(status).to_have_value(stage)
    expect(status).to_be_focused()
    expect(page.locator("#cnt-tracker")).to_have_text("1")
    assert not writes
    page.reload()
    expect(status).to_have_value("ACCEPTED")
    expect(page.locator(".tracker-insights")).to_contain_text("1 of 1 (100%)")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    accepted = stored(page)
    page.get_by_role("link", name="Discover", exact=True).click()
    stage_link = item.get_by_role("button", name="Accepted · View in Tracker")
    expect(stage_link).to_be_visible()
    expect(item.get_by_role("link", name="Direct Apply")).to_be_visible()
    expect(item.locator('[data-action="save"], [data-set-status="APPLIED"]')).to_have_count(0)
    if width >= 1024:
        panel = page.locator("#inspector")
        expect(panel.get_by_role("button", name="Accepted · View in Tracker")).to_be_visible()
        expect(panel.locator("[data-inspector-save]")).to_have_count(0)
    stage_link.press("Enter")
    expect(item.locator(".role-btn")).to_be_focused()
    expect(status).to_have_value("ACCEPTED")
    assert stored(page) == accepted


def test_legacy_statuses_duplicates_and_skipped_steps_do_not_invent_interviews(browser_app):
    page, _ = browser_app
    entries = {
        "1": {**role(1, "APPLIED"), "notes": "Prior note", "noteVersion": "original", "custom": 12},
        "2": role(2, title="  PLATFORM   ENGINEER "), "3": role(3, "SKIPPED"), "4": role(4, "NEW"),
    }
    seed(page, entries)
    expect(page.locator(".tracker-warning")).to_have_count(2)
    row(page, 1).get_by_role("button", name="Mark rejected").click()
    expect(row(page, 1).get_by_role("combobox")).to_have_value("REJECTED")
    row(page, 2).get_by_role("combobox").select_option("OFFER")
    expect(row(page, 2).get_by_role("combobox")).to_have_value("OFFER")
    expect(page.locator(".tracker-insights")).to_contain_text("0 of 1 (0%)")
    page.get_by_role("button", name="Hidden", exact=True).click()
    expect(row(page, 3)).to_be_visible()
    state = stored(page)
    assert state["3"] == entries["3"] and state["4"] == entries["4"]
    assert (state["1"]["notes"], state["1"]["noteVersion"], state["1"]["custom"]) == ("Prior note", "original", 12)


def test_private_details_rounds_and_optional_follow_up_stay_local(browser_app):
    page, _ = browser_app
    page.set_viewport_size({"width": 320, "height": 844})
    seed(page, {"1": role(1)})
    outbound = []
    page.on("request", lambda r: outbound.append(r.url + (r.post_data or "")))
    editor = edit(page, 1)
    expect(editor.get_by_label("Recruiter contacts")).to_be_hidden()
    editor.get_by_label("Private browser notes").fill("PrivateMarker <script>not markup</script>")
    editor.get_by_label("Follow-up date").fill("2001-01-01")
    editor.get_by_text("Preparation checklist & resume").click()
    editor.get_by_label("Review my answers").check()
    editor.get_by_text("Recruiter & referral contacts").click()
    editor.get_by_label("Recruiter contacts").fill("RecruiterMarker")
    editor.get_by_label("Referral contacts").fill("ReferralMarker")
    editor.get_by_text("Interview rounds", exact=True).click()
    for i in range(2):
        editor.get_by_role("button", name="Add round").click()
        editor.get_by_label("Round name").nth(i).fill(f"Stage {i}")
        editor.get_by_label("Round notes").nth(i).fill(f"RoundMarker {i}")
    editor.get_by_label("Round date").first.fill("2025-01-03")
    assert page.locator("#s-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    save(editor)
    expect(row(page, 1)).to_contain_text("Overdue")
    expect(page.locator(".tracker-insights")).to_contain_text("No applications marked")
    page.reload()
    page.get_by_role("button", name="Follow-ups due").click()
    editor = edit(page, 1)
    expect(editor.get_by_label("Private browser notes")).to_have_value("PrivateMarker <script>not markup</script>")
    expect(editor.get_by_label("Review my answers")).to_be_checked()
    expect(editor.get_by_label("Recruiter contacts")).to_have_value("RecruiterMarker")
    expect(editor.get_by_label("Referral contacts")).to_have_value("ReferralMarker")
    expect(editor.get_by_label("Round date").first).to_have_value("2025-01-03")
    expect(editor.get_by_label("Round notes").last).to_have_value("RoundMarker 1")
    editor.get_by_label("Follow-up date").clear()
    editor.get_by_text("Interview rounds", exact=True).click()
    editor.get_by_role("button", name="Remove round").first.click()
    save(editor)
    expect(page.locator("#main")).to_contain_text("No follow-ups due")
    assert len(stored(page)["1"]["journey"]["rounds"]) == 1
    assert not any("Marker" in request or "/api/alerts/" in request or "/api/apply/" in request for request in outbound)


def test_offers_separate_currencies_missing_values_and_one_time_pay(browser_app):
    page, _ = browser_app
    seed(page, {str(i): role(i, "OFFER", f"Role {i}") for i in range(1, 4)})
    writes = []
    page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
    for i, currency, bonus in [(1, "USD", "10.05"), (2, "USD", ""), (3, "INR", "0")]:
        editor = edit(page, i)
        editor.get_by_text("Offer & compensation").click()
        editor.get_by_label("Annual base").fill("100.25")
        editor.get_by_label("Annual bonus").fill(bonus)
        editor.get_by_label("Annualized equity").fill("20")
        editor.get_by_label("One-time signing bonus").fill("999")
        if i == 1:
            editor.get_by_role("button", name="Save details").click()
            expect(editor.locator("#jobNotesStatus")).to_contain_text("Choose a currency")
            editor.get_by_label("Annual base").fill("1e8")
            editor.get_by_role("button", name="Save details").click()
            expect(editor.locator("#jobNotesStatus")).to_contain_text("digits")
            editor.get_by_label("Annual base").fill("100.25")
            assert "journey" not in stored(page)["1"]
        editor.get_by_label("Offer currency").select_option(currency)
        save(editor)
    assert not writes
    page.reload()
    page.get_by_text("Compare offers (3)").click()
    usd = page.get_by_role("region", name="USD offers")
    expect(usd.locator("tbody tr")).to_have_count(2)
    expect(usd.locator("tr").filter(has_text="Role 1").locator("td").nth(3)).to_have_text("130.3")
    expect(usd.locator("tr").filter(has_text="Role 2").locator("td").nth(3)).to_have_text("—")
    expect(page.get_by_role("region", name="INR offers").locator("td").nth(3)).to_have_text("120.25")
    expect(page.locator(".tracker-insights")).to_contain_text("No applications marked")


def chrome_file(page, jobs, version=1):
    data = {"format": "ghostless-saved-jobs", "version": version, "jobs": jobs}
    page.locator('#trackerImport input[type="file"]').set_input_files({
        "name": "ghostless-saved-jobs.json", "mimeType": "application/json", "buffer": json.dumps(data).encode(),
    })
    return page.locator("#trackerImport")


def test_chrome_review_rejects_unsafe_links_and_deduplicates_without_fetching(browser_app):
    page, _ = browser_app
    existing = role(5, "APPLIED")
    existing["job"]["url"] += "?source=site"
    seed(page, {"5": existing})
    outbound = []
    page.on("request", lambda r: outbound.append(r.url))
    page.locator("#importChrome").click()
    uid = "12345678-abcd-4000-abcd-123456789012"
    base = "https://job-boards.greenhouse.io/example/jobs/1"
    # These actions were already open in another tab when the import completed.
    stale = page.context.new_page()
    opening = {**role(1)["job"], "url": base + "?source=feed"}
    stale.route("**/api/jobs?**", lambda route: route.fulfill(json={
        "items": [opening], "total": 1, "page_size": 40, "mode": "live_index",
    }))
    guest.open_app(stale)
    row(stale, 1).get_by_role("button", name="Date evidence").click()
    expect(stale.locator("#jobNotes")).to_be_editable()
    urls = [
        "https://boards.greenhouse.io/Example/jobs/1", base, base[:-1] + "5",
        f"https://jobs.lever.co/demo/{uid}", f"https://jobs.ashbyhq.com/demo/{uid}",
        "https://jobs.smartrecruiters.com/demo/33",
        base + "?email=private", base + "#token", base + "/apply", base.replace("https:", "http:"),
        base.replace("https://", "https://user@"), base.replace(".io/", ".io.example.test/"),
        base.replace(".io/", ".io:443/"), "javascript:alert(1)", "https://www.linkedin.com/jobs/view/1",
        "https://demo.wd5.myworkdayjobs.com/Jobs/job/Example/Engineer_R123",
    ]
    jobs = [{"company": "Example", "title": "<img src=x> Engineer", "url": url} for url in urls]
    jobs.append({**jobs[0], "title": "x" * 201, "url": base + "2"})
    review = chrome_file(page, jobs)
    expect(review.get_by_role("status")).to_contain_text("4 selected")
    expect(review.get_by_role("checkbox")).to_have_count(4)
    expect(review.locator("img")).to_have_count(0)
    assert stored(page) == {"5": existing}
    review.get_by_role("checkbox").last.uncheck()
    review.get_by_role("button", name="Import selected").click()
    expect(review).to_be_hidden()
    entries = stored(page)
    assert len(entries) == 4 and entries["5"] == existing
    assert {entry["job"]["url"] for entry in entries.values() if entry.get("chromeSave")} == {
        "https://job-boards.greenhouse.io/Example/jobs/1", urls[3], urls[4],
    }
    page.get_by_role("button", name="Review link").first.click()
    expect(page.locator("#trackerEditor")).to_contain_text("not verified")
    expect(page.locator("#trackerEditor form.check-form")).to_have_count(0)
    assert all(urlsplit(url).netloc == "ghostless.test" and "/api/" not in url for url in outbound)
    page.keyboard.press("Escape")
    stale.locator("#jobNotes").fill("Do not create another copy")
    expect(stale.locator("#jobNotesStatus")).to_contain_text("Duplicate posting")
    expect(stale.locator("#jobNotes")).to_have_value("Do not create another copy")
    stale.keyboard.press("Escape")
    row(stale, 1).get_by_role("button", name="Save", exact=True).click()
    expect(stale.locator("#toast")).to_contain_text("Duplicate posting")
    assert stored(page) == entries
    stale.close()


def test_discover_uses_the_imported_posting_key_without_replacing_its_saved_copy(browser_app):
    page, _ = browser_app
    seed(page, {})
    page.locator("#importChrome").click()
    review = chrome_file(page, [{"title": "My saved title", "company": "Example", "url": role(42)["job"]["url"]}])
    review.get_by_role("button", name="Import selected").click()
    expect(review).to_be_hidden()
    [(key, original)] = stored(page).items()
    assert key.startswith("chrome-") and original["chromeSave"] is True
    editor = edit(page, key)
    editor.get_by_label("Private browser notes").fill("IMPORTED_NOTE")
    save(editor)

    checked = "2025-12-03T00:00:00Z"
    feed = [
        {**role(n)["job"], "job_hash": f"public-{n}", "source_health_ok": 1,
         "source_last_checked_at": checked, "last_seen_at": checked, "source_retained": 0,
         "url": f"https://boards.greenhouse.io/EXAMPLE/jobs/{n}?ref=feed"}
        for n in (42, 43)
    ]
    page.route("**/api/jobs?**", lambda route: route.fulfill(json={
        "items": feed, "total": 2, "mode": "live_index", "page_size": 40, "index_state": "ready",
    }))
    traffic = []
    page.on("request", lambda r: traffic.append(r.url + (r.post_data or "")))
    discover = page.get_by_role("navigation", name="Main").get_by_role("link", name="Discover", exact=True)
    same, other = row(page, "public-42"), row(page, "public-43")

    def check_filter(selector):
        panel = page.locator("#filtersPanel > summary")
        panel.click()
        page.locator(selector).check()
        expect(same).to_have_count(0)
        expect(other.get_by_role("button", name="Save", exact=True)).to_be_visible()
        page.locator(selector).uncheck()
        expect(same).to_be_visible()
        panel.click()

    discover.click()
    expect(same.get_by_role("button", name="Saved · View in Tracker")).to_be_visible()
    expect(same.locator("[data-action=save], [data-set-status=APPLIED]")).to_have_count(0)
    expect(page.locator("#inspector [data-tracked-role]")).to_have_attribute("data-tracked-role", key)
    check_filter("#hideSaved")
    same.get_by_role("button", name="Date evidence").click()
    sheet = page.locator("#sheet")
    expect(sheet.locator("#sheetSave, #jobNotes")).to_have_count(0)
    expect(sheet).not_to_contain_text("IMPORTED_NOTE")
    sheet.get_by_role("button", name="Saved · View in Tracker").click()
    saved = row(page, key)
    expect(saved.locator(".role-btn")).to_be_focused()
    saved.get_by_role("button", name="Mark applied").click()
    saved.get_by_role("button", name="Mark interviewing").click()
    expect(saved.get_by_role("combobox")).to_have_value("INTERVIEWING")
    discover.click()
    expect(same.get_by_role("button", name="Interviewing · View in Tracker")).to_be_visible()
    check_filter("#hideApplied")
    same.locator(".job-more > summary").click()
    same.get_by_role("button", name="Hide role").click()
    expect(same).to_have_count(0)
    expect(other).to_be_visible()
    page.locator("#navTracker").click()
    page.get_by_role("button", name="Hidden", exact=True).click()
    saved.get_by_role("button", name="Review link").click()
    expect(page.locator("#trackerEditor")).to_contain_text("not verified")
    expect(page.locator("#jobNotes")).to_have_value("IMPORTED_NOTE")
    [(stored_key, entry)] = stored(page).items()
    assert stored_key == key and entry["status"] == "SKIPPED" and entry["hiddenFrom"] == "INTERVIEWING"
    assert entry["chromeSave"] and entry["job"] == original["job"]
    assert sum("/api/jobs?" in req for req in traffic) == 2  # Only the two Discover visits.
    assert not any(key in req or "IMPORTED_NOTE" in req or "greenhouse.io" in req or "/api/check-url" in req
                   for req in traffic)


def test_chrome_limits_and_changed_review_are_not_overwritten(browser_app):
    page, _ = browser_app
    seed(page, {})
    page.locator("#importChrome").click()
    jobs = [{"company": "Example", "title": f"Role {i}", "url": role(i)["job"]["url"]} for i in range(1, 102)]
    review = chrome_file(page, jobs[:100])
    expect(review.get_by_role("status")).to_contain_text("100 selected")
    for values, version in [(jobs, 1), ([], 1), (jobs[:1], 2)]:
        chrome_file(page, values, version)
        expect(review.get_by_role("status")).to_contain_text("Nothing imported")
        expect(review.get_by_role("button", name="Import selected")).to_be_disabled()
    chrome_file(page, jobs[:2])
    expect(review.get_by_role("status")).to_contain_text("2 selected")
    newer = {"2": {**role(2, "INTERVIEWING"), "notes": "Keep current"}}
    page.evaluate("([k, v]) => localStorage.setItem(k, JSON.stringify(v))", [guest.TRACKER_KEY, newer])
    review.get_by_role("button", name="Import selected").click()
    expect(review.get_by_role("status")).to_contain_text("changed in another tab")
    assert stored(page) == newer


@pytest.mark.parametrize("field,original,draft", [
    ("Private browser notes", "Saved note", "Unsent draft"),
    ("Follow-up date", "2026-06-10", "2026-07-22"),
])
def test_private_editor_merges_status_but_keeps_conflicting_draft(browser_app, field, original, draft):
    page, _ = browser_app
    seed(page, {"1": role(1)})
    other = page.context.new_page()
    other.goto(TRACKER)
    first = edit(page, 1)
    first.get_by_label(field).fill(original)
    row(other, 1).get_by_role("button", name="Mark applied").click()
    expect(row(other, 1).get_by_role("combobox")).to_have_value("APPLIED")
    second = edit(other, 1)
    second.get_by_label(field).fill(draft)
    save(first)
    second.get_by_role("button", name="Save details").click()
    expect(second.locator("#jobNotesStatus")).to_contain_text("draft was not saved")
    expect(second.get_by_label(field)).to_have_value(draft)
    entry = stored(page)["1"]
    assert entry["status"] == "APPLIED"
    assert (entry["notes"] if field == "Private browser notes" else entry["journey"]["followUp"]) == original


def test_private_save_failures_preserve_previous_role_and_edit(browser_app):
    page, _ = browser_app
    entries = {"1": {**role(1), "notes": "Original"}}
    seed(page, entries)
    editor = edit(page, 1)
    editor.get_by_label("Private browser notes").fill("Keep this draft")
    editor.get_by_label("Follow-up date").fill("2026-04-17")
    page.evaluate("() => { Storage.prototype.setItem = () => { throw new DOMException('Full', 'QuotaExceededError'); }; }")
    editor.get_by_role("button", name="Save details").click()
    expect(editor.locator("#jobNotesStatus")).to_contain_text("not saved")
    page.evaluate("() => { Object.defineProperty(navigator, 'locks', {value: undefined}); }")
    editor.get_by_role("button", name="Save details").click()
    expect(editor.locator("#jobNotesStatus")).to_contain_text("Web Locks")
    expect(editor.get_by_label("Private browser notes")).to_have_value("Keep this draft")
    assert stored(page) == entries


def hide_from_openings(page, key, title):
    card = row(page, key)
    card.locator(".job-more > summary").click()
    card.get_by_role("button", name="Hide role", exact=True).click()
    receipt = page.locator(".hidden-receipt")
    expect(receipt).to_contain_text(title)
    expect(row(page, key)).to_have_count(0)
    return receipt


@pytest.mark.parametrize("browser_app,width", [("live", 1366), ("touch", 390)], indirect=["browser_app"])
def test_hidden_role_has_in_place_undo_and_unhide_keeps_notes(browser_app, width):
    page, requests = browser_app
    page.set_viewport_size({"width": width, "height": 900})
    guest.open_app(page)
    cards = page.locator(".opening-list .job-card")
    count = cards.count()
    key = cards.first.get_attribute("data-job")
    title = cards.first.locator(".role-btn").inner_text()

    receipt = hide_from_openings(page, key, title)
    expect(receipt.get_by_role("button", name="Undo")).to_be_focused()
    expect(page.locator("#resultMeta")).to_contain_text("· 1 hidden on this browser")
    receipt.get_by_role("button", name="Undo").click()
    expect(row(page, key).locator(".role-btn")).to_be_focused()
    expect(page.locator(".hidden-receipt")).to_have_count(0)
    expect(cards).to_have_count(count)
    assert stored(page)[key]["status"] == "NEW"

    hide_from_openings(page, key, title).get_by_role("button", name="View hidden roles").click()
    expect(page.locator('[data-journey-filter="SKIPPED"]')).to_have_attribute("aria-pressed", "true")
    editor = edit(page, key)
    editor.get_by_label("Private browser notes").fill("KEEP_HIDDEN_NOTE")
    save(editor)
    row(page, key).get_by_role("button", name="Unhide · show in Openings").click()
    expect(row(page, key)).to_have_count(0)
    expect(page.locator("#cnt-tracker")).to_have_text("0")
    entry = stored(page)[key]
    assert entry["status"] == "NEW" and entry["notes"] == "KEEP_HIDDEN_NOTE"
    page.get_by_role("navigation", name="Main").get_by_role("link", name="Discover").click()
    expect(row(page, key)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not any("KEEP_HIDDEN_NOTE" in url for url in requests)


def test_hidden_tracked_role_unhides_back_to_its_stage(browser_app):
    page, _ = browser_app
    seed(page, {"1": {**role(1, "SKIPPED"), "hiddenFrom": "APPLIED", "notes": "Kept"}})
    page.get_by_role("button", name="Hidden", exact=True).click()
    hidden = row(page, 1)
    hidden.locator(".job-more > summary").click()
    expect(hidden.get_by_role("button", name="Unhide without tracking")).to_be_visible()
    hidden.get_by_role("button", name="Unhide · back to applied").click()
    expect(page.locator("#cnt-tracker")).to_have_text("1")
    entry = stored(page)["1"]
    assert entry["status"] == "APPLIED" and entry["notes"] == "Kept" and "hiddenFrom" not in entry


def test_stale_tab_hide_conflict_never_offers_undo_for_another_tabs_write(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    key = page.locator(".opening-list .job-card").first.get_attribute("data-job")
    other = page.context.new_page()
    guest.open_app(other)
    title = row(other, key).locator(".role-btn").inner_text()
    hide_from_openings(other, key, title)
    winner = stored(page)[key]["statusVersion"]

    card = row(page, key)
    card.locator(".job-more > summary").click()
    card.get_by_role("button", name="Hide role", exact=True).click()
    expect(page.locator("#toast")).to_contain_text("changed in another tab")
    expect(row(page, key)).to_have_count(0)
    expect(page.locator(".hidden-receipt")).to_have_count(0)
    assert stored(page)[key]["statusVersion"] == winner
