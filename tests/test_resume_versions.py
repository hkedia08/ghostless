"""Synthetic local resume journeys. All requests use the in-process guest fixture."""

import pytest

import test_saved_searches as guest

browser_app = guest.browser_app
expect = guest.playwright.expect
VERSIONS = "ghostless_resume_versions_v1"
ACTIVE = "ghostless_resume_text"


def versions(page):
    return page.evaluate("key => JSON.parse(localStorage.getItem(key))", VERSIONS)


def save_version(page, name, text):
    page.locator("#resumeTextarea").fill(text)
    page.get_by_label("Version name", exact=True).fill(name)
    page.get_by_role("button", name="Save new version").click()
    expect(page.locator("#resumeVersions option:checked")).to_have_text(name)
    expect(page.locator("#resumeVersions [role=status]")).to_contain_text("Version saved")
    return page.locator("#resumeVersions select").input_value()


def test_builder_only_formats_supplied_evidence_and_exports_the_edited_text(browser_app):
    page, requests = browser_app
    bodies = []
    page.on("request", lambda req: bodies.append(req.post_data or ""))
    page.set_viewport_size({"width": 320, "height": 840})
    guest.open_app(page)
    guest.open_resume(page)
    page.locator("#resumeBuilder summary").click()
    page.get_by_label("Name and contact").fill("PRIVATE_DRAFT")
    page.get_by_label("Experience or projects").fill("Built a test fixture\nReviewed a change")
    page.get_by_label("Skills", exact=True).fill("Python")
    assert page.locator("#s-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    page.get_by_role("button", name="Use draft in editor").click()
    editor = page.locator("#resumeTextarea")
    draft = "PRIVATE_DRAFT\n\nExperience or projects\nBuilt a test fixture\nReviewed a change\n\nSkills\nPython"
    expect(editor).to_have_value(draft)
    edited = draft + '\n<img id="not-markup">'
    editor.fill(edited)
    page.evaluate("""() => {
        navigator.clipboard.writeText = async text => { window.copied = text; };
        window.open = () => ({
            document: document.implementation.createHTMLDocument(),
            addEventListener() {},
            print() {
                window.printed = [this.document.body.textContent, this.document.images.length];
            }
        });
    }""")
    page.get_by_role("button", name="Copy resume").click()
    page.get_by_role("button", name="Print resume").click()
    assert page.evaluate("window.copied") == edited
    assert page.evaluate("window.printed") == [edited, 0]
    assert "PRIVATE_DRAFT" not in page.evaluate("JSON.stringify([localStorage, sessionStorage, history.state])")
    assert not any("PRIVATE_DRAFT" in value for value in requests + bodies)
    page.keyboard.press("Escape")
    expect(editor).to_have_count(0)
    guest.open_resume(page)
    expect(editor).to_have_value("")


def test_named_copies_are_explicit_and_cannot_reactivate_a_cleared_match(browser_app):
    page, requests = browser_app
    bodies = []
    page.on("request", lambda req: bodies.append(req.post_data or ""))
    guest.open_app(page)
    guest.open_resume(page)
    text = 'PRIVATE_BODY Python </textarea><img id="unsafe-text">'
    name = 'PRIVATE_LABEL </option><img id="unsafe-name">'
    version_id = save_version(page, name, text)
    assert version_id and page.evaluate("key => localStorage.getItem(key)", ACTIVE) is None
    page.reload()
    guest.open_resume(page)
    editor = page.locator("#resumeTextarea")
    select = page.locator("#resumeVersions select")
    expect(editor).to_have_value("")
    select.select_option(label=name)
    expect(editor).to_have_value("")
    page.get_by_role("button", name="Load version").click()
    expect(editor).to_have_value(text)
    expect(page.locator("#unsafe-text, #unsafe-name")).to_have_count(0)
    editor.fill("PRIVATE_EDIT Kubernetes")
    page.get_by_role("button", name="Save new version").click()
    expect(page.locator("#resumeVersions [role=status]")).to_contain_text("different version name")
    page.get_by_label("Version name", exact=True).fill("New label")
    page.get_by_role("button", name="Rename version").click()
    expect(select.locator("option:checked")).to_have_text("New label")
    assert versions(page)["items"] == [{"id": version_id, "name": "New label", "text": text}]
    page.get_by_role("button", name="Score & Rank Jobs Locally").click()
    expect(page.locator("#sheet")).to_have_attribute("aria-hidden", "true")
    assert page.evaluate("key => localStorage.getItem(key)", ACTIVE) == "PRIVATE_EDIT Kubernetes"
    guest.open_resume(page)
    page.get_by_role("button", name="Clear Resume").click()
    expect(page.locator("#sheet")).to_have_attribute("aria-hidden", "true")
    page.reload()
    guest.open_resume(page)
    expect(editor).to_have_value("")
    expect(select).to_have_value("")
    assert page.evaluate("async () => (await import('/static/js/core.js')).S.resumeText") == ""
    assert page.evaluate("key => localStorage.getItem(key)", ACTIVE) is None
    assert versions(page)["items"][0]["text"] == text
    assert "PRIVATE_" not in page.evaluate("JSON.stringify([sessionStorage, history.state])")
    assert not any("PRIVATE_" in value for value in requests + bodies)


def test_job_picker_is_local_idempotent_and_unlinks_only_deleted_versions(browser_app):
    page, requests = browser_app
    bodies = []
    page.on("request", lambda req: bodies.append(req.post_data or ""))
    guest.open_app(page)
    card = page.locator(".opening-list .job-card").first
    job = card.get_attribute("data-job")
    card.get_by_role("button", name="Date evidence").click()
    page.locator("#sheet [data-command=resume]").click()
    first = save_version(page, "General", "PRIVATE_ONE")
    second = save_version(page, "Technical", "PRIVATE_TWO")
    other = 'job"><img id="unsafe-job">'
    page.evaluate("""async ([job, key]) => {
        const versions = await import('/static/js/resume-versions.js');
        const body = document.getElementById('s-body');
        body.insertAdjacentHTML('beforeend', versions.renderResumeVersionPicker(job));
        versions.initResumeVersionPicker(body);
        versions.initResumeVersionPicker(body.lastElementChild);
        const set = Storage.prototype.setItem;
        window.writes = 0;
        Storage.prototype.setItem = function(k, value) {
            if (k === key) window.writes++;
            return set.call(this, k, value);
        };
    }""", [other, VERSIONS])
    expect(page.locator("#unsafe-job")).to_have_count(0)
    pickers = page.locator("#s-body [data-resume-picker]")
    expect(pickers).to_have_count(2)
    for index, version_id in enumerate([first, second]):
        picker = pickers.nth(index)
        picker.get_by_label("Resume version for this job").select_option(version_id)
        assert page.evaluate("window.writes") == index
        picker.get_by_role("button", name="Link version").click()
        expect(picker.get_by_role("status")).to_have_text("Linked on this browser.")
    assert page.evaluate("window.writes") == 2
    assert versions(page)["jobs"] == {job: first, other: second}
    assert page.evaluate("key => localStorage.getItem(key)", guest.TRACKER_KEY) is None
    page.get_by_label("Version name", exact=True).fill("Renamed")
    page.get_by_role("button", name="Rename version").click()
    expect(pickers.last.locator("option:checked")).to_have_text("Renamed")
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Delete version", exact=True).click()
    expect(pickers.last.locator("select")).to_have_value("")
    assert versions(page)["jobs"] == {job: first}
    pickers.first.locator("select").select_option(value="")
    pickers.first.get_by_role("button", name="Unlink version").click()
    expect(pickers.first.get_by_role("status")).to_have_text("Link removed.")
    assert versions(page)["jobs"] == {}
    assert not any("PRIVATE_" in value or "unsafe-job" in value for value in requests + bodies)


@pytest.mark.parametrize("raw", ["{broken", '{"version":1,"items":[],"jobs":{"a":"missing"}}'])
def test_corrupt_library_requires_explicit_recovery_and_keeps_active_text(browser_app, raw):
    page, _ = browser_app
    guest.open_app(page)
    page.evaluate("([key, raw]) => localStorage.setItem(key, raw)", [VERSIONS, raw])
    page.evaluate("async () => (await import('/static/js/resume-matcher.js')).setResumeText('Synthetic active', {silent: true})")
    guest.open_resume(page)
    expect(page.locator("#resumeVersions [role=status]")).to_contain_text("could not be read")
    expect(page.get_by_role("button", name="Save new version")).to_be_disabled()
    page.get_by_role("button", name="Retry storage").click()
    assert page.evaluate("key => localStorage.getItem(key)", VERSIONS) == raw
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Delete all versions").click()
    expect(page.get_by_role("button", name="Save new version")).to_be_enabled()
    assert versions(page) is None
    assert page.evaluate("key => localStorage.getItem(key)", ACTIVE) == "Synthetic active"


def test_blocked_reads_and_quota_never_overwrite_previous_versions(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    guest.open_resume(page)
    save_version(page, "One", "Original")
    previous = versions(page)
    page.keyboard.press("Escape")
    page.evaluate("""key => {
        const get = Storage.prototype.getItem;
        Storage.prototype.getItem = function(k) {
            if (k === key) throw new DOMException('Blocked', 'SecurityError');
            return get.call(this, k);
        };
        window.allowReads = () => { Storage.prototype.getItem = get; };
    }""", VERSIONS)
    guest.open_resume(page)
    status = page.locator("#resumeVersions [role=status]")
    expect(status).to_contain_text("unavailable")
    page.locator("#resumeTextarea").fill("Unsaved edit")
    page.evaluate("""() => {
        window.allowReads();
        Storage.prototype.setItem = () => { throw new DOMException('Full', 'QuotaExceededError'); };
    }""")
    page.get_by_role("button", name="Retry storage").click()
    page.get_by_label("Version name", exact=True).fill("Two")
    page.get_by_role("button", name="Save new version").click()
    expect(status).to_contain_text("Not saved")
    expect(page.locator("#resumeTextarea")).to_have_value("Unsaved edit")
    assert versions(page) == previous


def test_versions_are_read_only_without_shared_locks(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    guest.open_resume(page)
    save_version(page, "Copy", "Synthetic evidence")
    page.keyboard.press("Escape")
    page.evaluate("Object.defineProperty(navigator, 'locks', {value: undefined})")
    guest.open_resume(page)
    expect(page.locator("#resumeVersions [role=status]")).to_contain_text("Web Locks")
    page.locator("#resumeVersions select").select_option(label="Copy")
    for label in ("Save new version", "Rename version", "Delete version", "Delete all versions"):
        expect(page.get_by_role("button", name=label, exact=True)).to_be_disabled()
    page.get_by_role("button", name="Load version").click()
    expect(page.locator("#resumeTextarea")).to_have_value("Synthetic evidence")
    assert page.evaluate("key => localStorage.getItem(key)", ACTIVE) is None


def test_another_tab_clearing_cancels_pending_file_and_rejects_stale_version_write(browser_app):
    first, _ = browser_app
    guest.open_app(first)
    guest.open_resume(first)
    save_version(first, "One", "Synthetic original")
    first.get_by_role("button", name="Score & Rank Jobs Locally").click()
    expect(first.locator("#sheet")).to_have_attribute("aria-hidden", "true")
    second = first.context.new_page()
    guest.open_app(second)
    guest.open_resume(second)
    expect(second.locator("#resumeTextarea")).to_have_value("Synthetic original")
    second.evaluate("""async key => {
        const {handleResumeFile} = await import('/static/js/drawers.js');
        window.pendingFile = handleResumeFile({name: 'delayed.txt', type: 'text/plain',
            text: () => new Promise(resolve => { window.finishFile = resolve; })});
        await new Promise(held => {
            navigator.locks.request(key, () => new Promise(resolve => { window.release = resolve; held(); }));
        });
    }""", VERSIONS)
    second.locator("#resumeVersions select").select_option(label="One")
    second.get_by_label("Version name", exact=True).fill("Stale")
    second.get_by_role("button", name="Rename version").click()
    expect(second.locator("#resumeVersions")).to_have_attribute("aria-busy", "true")
    first.evaluate("key => localStorage.removeItem(key)", VERSIONS)
    expect(second.locator("#resumeVersions select")).to_be_disabled()
    second.evaluate("window.release()")
    expect(second.locator("#resumeVersions [role=status]")).to_contain_text("changed in another tab")
    guest.open_resume(first)
    first.get_by_role("button", name="Clear Resume").click()
    expect(second.locator("#resumeTextarea")).to_have_value("")
    second.evaluate("async () => { window.finishFile('Do not restore'); await window.pendingFile; }")
    assert versions(second) is None
    assert second.evaluate("key => localStorage.getItem(key)", ACTIVE) is None
    assert second.evaluate("async () => (await import('/static/js/core.js')).S.resumeText") == ""
