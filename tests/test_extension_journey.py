"""Exercise the real extension scripts on synthetic pages, without installing an extension or calling an ATS."""

import json
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import urldefrag, urlsplit

import pytest

playwright = pytest.importorskip("playwright.sync_api")
expect = playwright.expect
EXT = Path(__file__).resolve().parents[1] / "extension"
MANIFEST = json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))
GREENHOUSE = "https://boards.greenhouse.io/Acme/jobs/42?ref=private#app"
CANONICAL = "https://job-boards.greenhouse.io/Acme/jobs/42"
UUID = "12345678-1234-1234-1234-123456789abc"
KEY = "ghostless_saved_jobs_v1"
FORM = """
<form id="application_form" method="post">
  <p><label for="first_name">First name *</label> <input id="first_name" name="job_application[first_name]"></p>
  <p><label for="last_name">Last name</label> <input id="last_name" name="last_name" value="Existing"></p>
  <p><label for="email">Email</label> <input id="email" name="email" type="email"></p>
  <p><label for="phone">Phone number</label> <input id="phone" name="phone" type="tel"></p>
  <label>Reference email<input type="email" name="question_email"></label>
  <fieldset><legend>Voluntary disclosure</legend><label>Gender<input name="gender"></label></fieldset>
  <input type="file" name="resume"><textarea name="answers"></textarea>
  <button type="submit">Send application</button>
</form>
"""

# Load the real scripts with an in-memory Chrome API and fake X-Ray responses.
# A same-origin frame keeps the popup DOM separate from the synthetic application.
CHROME = """
() => {
  const signal = () => {
    const listeners = [];
    return {addListener: fn => listeners.push(fn), emit: (...args) => listeners.forEach(fn => fn(...args))};
  };
  const state = window.fixture = {
    tab: {id: 7, windowId: 3, active: true, status: "complete", url: location.href},
    local: {}, messages: [], network: [], approvals: [], submits: 0, connections: 0
  };
  const runtime = {
    id: "abcdefghijklmnopabcdefghijklmnop", getURL: path => `chrome-extension://${runtime.id}/${path}`,
    onMessage: signal(), onConnect: signal(), onStartup: signal(),
    sendMessage(message) {
      state.messages.push(message);
      return new Promise(resolve => runtime.onMessage.emit(message, {id: runtime.id}, resolve));
    }
  };
  const tabs = {
    query: async () => [structuredClone(state.tab)], onActivated: signal(), onUpdated: signal(),
    connect(id, {frameId, name}) {
      if (id !== state.tab.id || frameId !== 0) throw Error("wrong tab or frame");
      state.connections++;
      const popup = {name, onMessage: signal(), onDisconnect: signal()};
      const page = {name, onMessage: signal(), onDisconnect: signal(),
        sender: {id: runtime.id, url: runtime.getURL(state.sender || "popup.html")}};
      let open = true;
      for (const [from, to] of [[popup, page], [page, popup]]) {
        from.postMessage = message => {
          if (from === popup) state.approvals.push(structuredClone(message));
          queueMicrotask(() => { if (open) to.onMessage.emit(structuredClone(message)); });
        };
        from.disconnect = () => {
          if (!open) return;
          open = false;
          queueMicrotask(() => to.onDisconnect.emit());
        };
      }
      queueMicrotask(() => runtime.onConnect.emit(page));
      return popup;
    }
  };
  const local = {
    setAccessLevel: async ({accessLevel}) => { state.access = accessLevel; },
    get: async key => ({[key]: structuredClone(state.local[key])}),
    set: async update => {
      if (state.failWrite) throw Error("quota");
      Object.assign(state.local, structuredClone(update));
    }
  };
  window.fakeChrome = {runtime, tabs, storage: {local}};
  Object.assign(window.chrome ||= {}, fakeChrome);
  window.fetch = async (url, options) => {
    state.network.push([url, options.method, options.credentials, options.body ?? null]);
    const [ats, slug, job_id] = new URL(url).pathname.split("/").slice(-3);
    return Response.json({job: {ats, slug, job_id, title: "Engineer", company: "Acme", tier: "ACTIVE",
      first_published: "2025-01-01", badge_label: "ACTIVE"}});
  };
  document.addEventListener("submit", e => { e.preventDefault(); state.submits++; }, true);
}
"""


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as pw:
        instance = pw.chromium.launch()
        yield instance
        instance.close()


@pytest.fixture()
def journey(browser):
    context = browser.new_context(service_workers="block", viewport={"width": 1100, "height": 850})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    assets = {f"/ext/{path.name}": path for path in EXT.iterdir() if path.suffix in (".js", ".html", ".css")}

    def open_fixture(url=GREENHOUSE, form=FORM, saved=None):
        def serve(route):
            request = route.request
            path = urlsplit(request.url).path
            if request.method == "GET" and urldefrag(request.url).url == urldefrag(url).url:
                route.fulfill(content_type="text/html", body=(
                    f'<!doctype html><link rel="icon" href="data:,"><h1 class="app-title">Engineer</h1>{form}'))
            elif request.method == "GET" and path in assets:
                route.fulfill(path=assets[path])
            else:
                errors.append(f"Unexpected request: {request.method} {path}")
                route.abort()

        context.route("**/*", serve)
        page.goto(url)
        page.evaluate(CHROME)
        if saved is not None:
            page.evaluate("([key, rows]) => { fixture.local[key] = rows; }", [KEY, saved])
        page.evaluate("async path => { await import(path); }", "/ext/" + MANIFEST["background"]["service_worker"])
        for script in MANIFEST["content_scripts"]:
            if any(fnmatchcase(url, pattern) for pattern in script["matches"]):
                for name in script["js"]:
                    page.add_script_tag(url="/ext/" + name)
        page.add_init_script("if (self !== top) Object.assign(window.chrome ||= {}, top.fakeChrome);")
        page.evaluate("""path => {
          const frame = document.createElement('iframe');
          frame.id = 'popup';
          frame.style.cssText = 'position:absolute;top:0;left:560px;width:368px;height:800px;border:0';
          frame.src = path;
          document.body.append(frame);
        }""", "/ext/" + MANIFEST["action"]["default_popup"])
        popup = page.frame_locator("#popup")
        expect(popup.locator("#activeTabBody")).not_to_contain_text("Inspecting")
        return page, popup

    yield open_fixture
    context.close()
    assert not errors, errors


def download(page, popup):
    with page.expect_download() as pending:
        popup.locator("#exportJobs").click()
    assert pending.value.suggested_filename == "ghostless-saved-jobs.json"
    return json.loads(pending.value.path().read_text(encoding="utf-8"))


def test_xray_save_flag_duplicate_export_and_remove(journey):
    page, popup = journey()
    expect(page.locator("[data-ghostless-badge] button")).to_contain_text("ACTIVE")
    expect(popup.locator(".dates-grid")).to_contain_text("2025-01-01")
    assert page.evaluate("fixture.local") == {}
    assert page.evaluate("fixture.access") == "TRUSTED_CONTEXTS"
    popup.locator("#saveTab").press("Enter")
    expect(popup.get_by_label("Job title")).to_have_value("Engineer")
    popup.get_by_label("Job title").fill("Engineer <b>II</b>")
    popup.get_by_label("Location (optional)").fill("Remote")
    popup.locator("#saveForm button").click()
    expect(popup.locator(".saved-job a")).to_have_attribute("href", CANONICAL)
    expect(popup.locator(".saved-job b")).to_have_count(0)
    popup.locator(".saved-job button").first.click()
    expect(popup.locator(".saved-job")).to_contain_text("Marked applied")
    popup.locator("#backBtn").click()
    expect(popup.locator("#savedStatus")).to_contain_text("marked this job applied")
    expect(popup.locator("#contactBtn")).to_be_disabled()
    popup.locator("#urlInput").fill(CANONICAL.lower() + "/?utm_source=private#ref")
    popup.locator("#saveLink").click()
    expect(popup.locator("#notice")).to_contain_text("Already marked applied")
    expect(popup.locator(".saved-job")).to_have_count(1)
    assert download(page, popup) == {
        "format": "ghostless-saved-jobs", "version": 1,
        "jobs": [{"title": "Engineer <b>II</b>", "company": "Acme", "url": CANONICAL, "location": "Remote"}],
    }
    assert "private" not in page.evaluate("JSON.stringify([fixture.messages, fixture.network, fixture.local])")
    assert page.evaluate("fixture.network") == [
        ["https://getghostless.vercel.app/api/ext/check/greenhouse/Acme/42", "GET", "omit", None]
    ]
    popup.locator(".saved-job button").last.click()
    expect(popup.locator("#exportJobs")).to_be_disabled()
    assert page.evaluate("key => fixture.local[key]", KEY) == []
    popup.locator("#backBtn").click()
    expect(popup.locator("#contactBtn")).to_be_enabled()


def test_paste_only_public_listings_without_lookup(journey):
    page, popup = journey("https://www.linkedin.com/jobs/view/123", "")
    expect(popup.locator("#listingActions")).to_be_hidden()
    invalid = [
        "http://boards.greenhouse.io/acme/jobs/1", "https://user@boards.greenhouse.io/acme/jobs/1",
        "https://boards.greenhouse.io:443/acme/jobs/1", "https://boards.greenhouse.io.other.test/acme/jobs/1",
        "https://boards.greenhouse.io/acme/jobs/1/private", "https://boards.greenhouse.io/acme/../acme/jobs/1",
        "https://jobs.ashbyhq.com/acme/unknown", "https://www.indeed.com/viewjob?jk=42",
        f"https://jobs.lever.co/acme/{UUID}/apply/secret", "https://jobs.smartrecruiters.com/acme/9%2Fprivate",
    ]
    for url in invalid:
        popup.locator("#urlInput").fill(url)
        popup.locator("#saveLink").click()
        expect(popup.locator("#notice")).to_contain_text("direct public HTTPS")
    assert page.evaluate("fixture.local") == {}
    for url in [f"https://jobs.lever.co/acme/{UUID.upper()}/apply?src=private",
                f"https://jobs.ashbyhq.com/acme/{UUID}/application#private",
                "https://jobs.smartrecruiters.com/Acme/555-engineer?utm_source=private"]:
        popup.locator("#urlInput").fill(url)
        popup.locator("#saveLink").click()
        popup.get_by_label("Job title").fill("Engineer")
        popup.get_by_label("Company", exact=True).fill("Acme")
        popup.locator("#saveForm button").click()
        expect(popup.locator("#savedPanel")).to_be_visible()
        popup.locator("#backBtn").click()
    popup.locator("#savedBtn").click()
    assert download(page, popup)["jobs"] == [
        {"title": "Engineer", "company": "Acme", "url": url} for url in (
            "https://jobs.smartrecruiters.com/Acme/555",
            f"https://jobs.ashbyhq.com/acme/{UUID}", f"https://jobs.lever.co/acme/{UUID}",
        )
    ]
    assert page.evaluate("fixture.network") == []


def test_capacity_and_failed_write_preserve_the_list(journey):
    jobs = [{"title": "Role", "company": "Acme", "url": f"{CANONICAL}0{i}", "applied": False} for i in range(100)]
    page, popup = journey(saved=jobs)
    popup.locator("#saveTab").click()
    expect(popup.locator("#notice")).to_contain_text("List full")
    assert len(download(page, popup)["jobs"]) == 100
    page.evaluate("fixture.failWrite = true")
    popup.locator(".saved-job").first.locator("button").last.click()
    expect(popup.locator("#notice")).to_contain_text("Could not update")
    assert page.evaluate("key => fixture.local[key]", KEY) == jobs


def test_invalid_storage_disables_export_and_fill_but_not_xray(journey):
    jobs = [{"title": "Role", "company": "Acme", "url": GREENHOUSE, "applied": False}]
    page, popup = journey(saved=jobs)
    expect(popup.locator(".dates-grid")).to_be_visible()
    expect(popup.locator("#notice")).to_contain_text("Saved jobs unavailable")
    for selector in ("#saveTab", "#savedBtn", "#exportJobs", "#contactBtn"):
        expect(popup.locator(selector)).to_be_disabled()
    assert page.evaluate("key => fixture.local[key]", KEY) == jobs


def test_approve_individual_values_only_and_never_submit(journey):
    page, popup = journey()
    assert page.evaluate("fixture.connections") == 0
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        assert popup.locator(".shell").evaluate("el => el.scrollWidth <= el.clientWidth")
    popup.locator("#contactBtn").press("Enter")
    expect(popup.locator("#contactFields label")).to_have_text(["First name", "Email", "Phone"])
    popup.get_by_label("First name").fill("Robin")
    popup.get_by_label("Email", exact=True).fill("robin@example.test")
    popup.get_by_label("Phone", exact=True).fill("+1 555 0100")
    popup.locator("#reviewFields").click()
    expect(popup.locator("#fillFields")).to_be_disabled()
    popup.get_by_label("First name: Robin").press("Space")
    popup.locator("#editFields").click()
    popup.locator("#reviewFields").click()
    expect(popup.locator("#fillFields")).to_be_disabled()
    popup.get_by_label("First name: Robin").check()
    popup.get_by_label("Email: robin@example.test").check()
    assert page.evaluate("fixture.approvals") == []
    expect(page.locator("#first_name")).to_have_value("")
    popup.locator("#fillFields").press("Enter")
    expect(popup.locator("#contactStep")).to_contain_text("Filled 2")
    expect(page.locator("#first_name")).to_have_value("Robin")
    expect(page.locator("#email")).to_have_value("robin@example.test")
    expect(page.locator("#last_name")).to_have_value("Existing")
    assert page.locator("#phone, [name=question_email], [name=gender], input[type=file], textarea").evaluate_all(
        "els => els.every(el => !el.value)")
    assert page.evaluate("fixture.submits") == 0
    assert page.evaluate("fixture.approvals") == [
        {"type": "FILL_APPROVED", "values": {"first_name": "Robin", "email": "robin@example.test"}}
    ]
    assert page.evaluate("fixture.local") == {}
    assert "robin" not in page.evaluate("JSON.stringify([fixture.messages, fixture.network]).toLowerCase()")
    expect(popup.locator("#contactFields input")).to_have_count(0)


def test_lever_review_ignores_mislabelled_phone_and_cancels(journey):
    form = """<form id="application-form" method="post">
        <label>Full name *<input name="name"></label>
        <label>Email<input name="email" type="email"></label>
        <label>Reference's phone<input name="phone" type="tel"></label></form>"""
    page, popup = journey(f"https://jobs.lever.co/acme/{UUID}/apply", form)
    popup.locator("#contactBtn").click()
    expect(popup.locator("#contactFields label")).to_have_text(["Full name", "Email"])
    popup.get_by_label("Full name").fill("Robin Sample")
    popup.locator("#reviewFields").click()
    popup.get_by_label("Full name: Robin Sample").check()
    popup.locator("#backBtn").click()
    assert page.evaluate("fixture.approvals") == []
    expect(page.locator("[name=name]")).to_have_value("")
    popup.locator("#contactBtn").click()
    expect(popup.get_by_label("Full name")).to_have_value("")


def test_hidden_disabled_and_readonly_fields_never_offered(journey):
    form = FORM.replace('id="phone"', 'id="phone" style="display:none"').replace(
        'id="first_name"', 'id="first_name" readonly').replace('id="email"', 'id="email" disabled')
    page, popup = journey(form=form)
    popup.locator("#contactBtn").click()
    expect(popup.locator("#contactStep")).to_contain_text("fill manually")
    assert page.evaluate("fixture.approvals") == []


@pytest.mark.parametrize("change", [
    "fixture.tab.id++",
    "fixture.tab.url += 'changed'",
    "document.querySelector('#email').value = 'existing@example.test'",
])
def test_recheck_tab_form_and_empty_fields_at_confirmation(journey, change):
    page, popup = journey()
    popup.locator("#contactBtn").click()
    popup.get_by_label("First name").fill("Robin")
    popup.locator("#reviewFields").click()
    popup.get_by_label("First name: Robin").check()
    page.evaluate(f"() => {{ {change}; }}")
    popup.locator("#fillFields").click()
    expect(popup.locator("#contactStep")).to_contain_text("changed")
    expect(page.locator("#first_name")).to_have_value("")
    assert page.evaluate("fixture.submits") == 0


@pytest.mark.parametrize("change", [
    "const form = document.querySelector('form'); form.replaceWith(form.cloneNode(true))",
    "document.querySelector('#first_name').readOnly = true",
    "history.pushState({}, '', '/Acme/jobs/43')",
    "chrome.tabs.onActivated.emit({tabId: 8, windowId: 3})",
])
def test_live_changes_cancel_pending_approval(journey, change):
    page, popup = journey()
    popup.locator("#contactBtn").click()
    popup.get_by_label("First name").fill("Robin")
    popup.locator("#reviewFields").click()
    popup.get_by_label("First name: Robin").check()
    page.evaluate(f"() => {{ {change}; }}")
    expect(popup.locator("#contactStep")).to_contain_text("changed")
    expect(popup.locator("#fillFields")).to_be_hidden()
    assert page.evaluate("fixture.approvals") == []
    expect(page.locator("#first_name")).to_have_value("")


@pytest.mark.parametrize("trigger,target,replacement", [
    ("first_name", "email", "existing@example.test"),
    ("email", "first_name", "Changed"),
])
def test_synchronous_host_change_stops_remaining_writes(journey, trigger, target, replacement):
    page, popup = journey()
    page.evaluate("""([trigger, target, replacement]) => document.getElementById(trigger).addEventListener('input', () => {
      document.getElementById(target).value = replacement;
    })""", [trigger, target, replacement])
    popup.locator("#contactBtn").click()
    popup.get_by_label("First name").fill("Robin")
    popup.get_by_label("Email", exact=True).fill("robin@example.test")
    popup.locator("#reviewFields").click()
    popup.get_by_label("First name: Robin").check()
    popup.get_by_label("Email: robin@example.test").check()
    popup.locator("#fillFields").click()
    expect(popup.locator("#contactStep")).to_contain_text("changed")
    expect(popup.locator("#contactStep")).not_to_contain_text("Filled")
    expect(page.locator("#" + target)).to_have_value(replacement)
    assert page.evaluate("fixture.submits") == 0


@pytest.mark.parametrize("extra", [
    '<input type="password">', '<input type="hidden" name="email">', '<input id="first_name">',
])
def test_ambiguous_or_credential_forms_offer_no_fill(journey, extra):
    page, popup = journey(form=FORM.replace("</form>", extra + "</form>"))
    popup.locator("#contactBtn").click()
    expect(popup.locator("#contactStep")).to_contain_text("fill manually")
    expect(popup.locator("#contactFields input")).to_have_count(0)
    assert page.evaluate("fixture.approvals") == []


def test_non_popup_sender_cannot_start_review(journey):
    page, popup = journey()
    page.evaluate("fixture.sender = 'other.html'")
    popup.locator("#contactBtn").click()
    expect(popup.locator("#contactStep")).to_contain_text("disconnected")
    expect(popup.locator("#contactFields input")).to_have_count(0)
    assert page.evaluate("fixture.approvals") == []
