"""Local comparisons on synthetic listings using the in-process guest browser fixture."""

import math

import pytest

import test_saved_searches as guest

browser_app = guest.browser_app
expect = guest.playwright.expect


def listing(key, title, **fields):
    checked = "2025-12-01T00:00:00Z"
    return {
        "job_hash": key, "title": title, "company_name": "Tech", "url": f"https://jobs.example.test/{key}",
        "last_seen_at": checked, "source_last_checked_at": checked, "source_health_ok": 1, "source_truncated": 0,
        "source_fail_streak": 0, "source_retained": 0, "scout_source_verified": True, **fields,
    }


def open_detail(page, jobs, resume=""):
    page.evaluate("""async ({jobs, resume}) => {
        const {S} = await import('/static/js/core.js');
        const matcher = await import('/static/js/resume-matcher.js');
        matcher.setResumeText(resume, {persist: false, silent: true});
        S.loadedJobs = jobs;
        matcher.computeMatchesForJobs(jobs);
        (await import('/static/js/drawers.js')).openJobDetail(jobs[0].job_hash);
    }""", {"jobs": jobs, "resume": resume})


def test_drawer_explains_the_actual_page_rank_not_a_single_job_rescore(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    open_detail(page, [listing("a", "Python Quasar"), listing("b", "Python")], "quasar")
    # Quasar appears in one document, Python in both. Neither is a shared skill.
    rare, common = 1 + math.log(2), 1 + math.log(4 / 3)
    points = round(68 * rare / math.hypot(rare, common))
    rank = page.locator("#sheet .match-rank")
    expect(rank.locator("summary")).to_contain_text(f"Why {points} keyword points")
    rank.locator("summary").click()
    expect(rank).to_contain_text("Listings scored together: 2")
    expect(rank).to_contain_text("Top shared words: quasar")
    expect(rank).to_contain_text("0 of 1 recognized terms")
    expect(rank).to_contain_text("not a percentage")
    evidence = page.locator("#sheet .match-evidence").first
    expect(evidence).to_contain_text("Limited evidence · Title only")
    expect(evidence.locator("dt")).to_have_text("Other mentions")
    expect(evidence).to_contain_text("Not found in resume text: python")
    expect(evidence).not_to_contain_text("missing skill")


def test_card_contract_counts_uncapped_aliases_and_ignores_metadata_only_evidence(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    result = page.evaluate("""async jobs => {
        const m = await import('/static/js/resume-matcher.js');
        const options = {persist: false, silent: true};
        m.setResumeText('Python Go Rust Java C++ SQL Kubernetes Terraform', options);
        const matches = m.computeMatchesForJobs(jobs);
        const match = matches.get('many');
        const card = document.createElement('article');
        card.innerHTML = m.renderMatchSummary(jobs[0], match);
        const details = m.renderRankExplanation(jobs[0]);
        const empty = [m.renderMatchSummary(jobs[1], matches.get('metadata')),
                       m.renderMatchSummary(jobs[0], null)];
        m.setResumeText('', options);
        empty.push(m.renderMatchSummary(jobs[0], match), m.renderRankExplanation(jobs[0]));
        return {match, details, empty, text: card.textContent, markup: !!card.querySelector('[data-probe]'),
                command: card.querySelector('button')?.dataset.command};
    }""", [
        listing("many", "Engineer <b data-probe>test</b>", description_snippet="Python Go Rust Java C++ SQL K8s Terraform"),
        listing("metadata", "Engineer", company_name="Redis", domain="Python", location="Go"),
    ])
    assert set(result["match"]) == {"score", "matched", "missing"}
    assert len(result["match"]["matched"]) == 6 and not result["match"]["missing"]
    assert "8 of 8" in result["details"] and "Bonus: 12 of 12" in result["details"]
    assert result["empty"] == ["", "", "", ""]
    assert "python" in result["text"] and "%" not in result["text"] and not result["markup"]
    assert result["command"] == "prepare"


def test_negated_skill_mentions_earn_no_rank_or_shared_card_evidence(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    result = page.evaluate("""async jobs => {
        const m = await import('/static/js/resume-matcher.js');
        m.setResumeText('Kubernetes Docker Python', {persist: false, silent: true});
        const matches = m.computeMatchesForJobs(jobs);
        return Object.fromEntries(jobs.map(job => {
            const card = document.createElement('div');
            card.innerHTML = m.renderMatchSummary(job, matches.get(job.job_hash));
            return [job.job_hash, {...matches.get(job.job_hash), card: card.textContent.replace(/\\s+/g, ' ').trim(),
                                   rank: m.renderRankExplanation(job)}];
        }));
    }""", [
        listing("negated", "Engineer", description_snippet="Kubernetes is not required. You will build APIs."),
        listing("positive", "Engineer", description_snippet="Operate Kubernetes clusters."),
        listing("mixed", "Engineer", description_snippet="Python required; Docker isn't needed. Kubernetes is not required."),
        listing("both", "Engineer", description_snippet="Kubernetes is not required. Bonus points for Kubernetes."),
        listing("contrast", "Engineer", description_snippet="Python is required, but Kubernetes is not required."),
        listing("leading", "Engineer", description_snippet="No Kubernetes required, Python is required."),
        listing("list", "Engineer", description_snippet="Python, Kubernetes are not required."),
        listing("need", "Engineer", description_snippet="You do not need Kubernetes, Docker or Python."),
        listing("experience", "Engineer", description_snippet="No experience required with Python, Kubernetes, or Docker."),
        listing("contrast_not", "Engineer", description_snippet="We need Python, not Kubernetes."),
        listing("relocation", "Kubernetes Engineer (no relocation)",
                description_snippet="Kubernetes experience required, no relocation."),
    ])
    negated = result["negated"]
    assert negated["score"] == 5 and negated["matched"] == negated["missing"] == []
    assert negated["card"] == "" and "No recognized terms in the listing" in negated["rank"]
    assert result["positive"]["matched"] == ["kubernetes"] and "Shared skill terms kubernetes" in result["positive"]["card"]
    assert result["mixed"]["matched"] == ["python"] and not result["mixed"]["missing"]
    assert "1 of 1 recognized terms" in result["mixed"]["rank"]
    assert result["both"]["matched"] == ["kubernetes"]
    assert result["contrast"]["matched"] == result["leading"]["matched"] == ["python"]
    assert result["list"]["matched"] == [] and result["list"]["card"] == ""
    for case in ("need", "experience"):
        assert result[case]["matched"] == [] and result[case]["score"] == negated["score"]
    assert result["contrast_not"]["matched"] == ["python"]
    assert result["relocation"]["matched"] == ["kubernetes"]
    assert result["positive"]["score"] > negated["score"]

    open_detail(page, [listing("negated", "Engineer", description_snippet="Kubernetes is not required.")],
                "Kubernetes")
    expect(page.locator("#sheet .match-summary")).to_have_count(0)
    evidence = page.locator("#sheet .match-evidence").first
    expect(evidence.locator("dt")).to_have_text("Other mentions")
    expect(evidence).to_contain_text("In resume text: kubernetes")


@pytest.mark.parametrize("width,theme", [(320, "light"), (1280, "dark")])
def test_private_description_self_checks_and_editable_referral(browser_app, width, theme):
    page, _ = browser_app
    page.set_viewport_size({"width": width, "height": 850})
    guest.open_app(page)
    if theme == "light":
        page.locator("#themeBtn").click()
    traffic = []
    page.on("request", lambda req: traffic.append((req.url, req.post_data)))
    page.evaluate("""() => {
        window.clipboardCalls = [];
        navigator.clipboard.writeText = async value => { window.clipboardCalls.push(value); };
    }""")
    assert page.evaluate("window.clipboardCalls") == []
    open_detail(page, [listing("prep", "Platform Engineer", department="Infrastructure", company_name="Fixture")],
                "SYNTHETIC_RESUME_ONLY\nTested k8s with C++.")
    expect(page.locator("#sheet")).to_contain_text("Title and department only")
    page.locator("#draftFromDetail").click()
    draft = page.locator("#prepDraft")
    expect(draft).to_be_focused()
    original = draft.input_value()
    assert "Platform Engineer" in original and "Fixture" in original and "https://jobs.example.test/prep" in original
    assert "k8s" not in original and "SYNTHETIC_RESUME_ONLY" not in original
    page.locator("#prepSkills").fill("C++, Go, Python")
    page.locator("#prepDescription").fill(
        "PRIVATE_JOB_ONLY. You will build <b data-probe>pipelines</b>.\n"
        "Required qualifications:\n- Python\n- Kubernetes\n- 5+ years of experience building services.\n"
        "Preferred: C++ and PostgreSQL. Java is not required. Django or Rust required."
    )
    evidence = page.locator("#prepEvidence")
    expect(evidence.locator(".role-excerpt")).to_have_text("You will build <b data-probe>pipelines</b>.")
    expect(evidence.locator("[data-probe]")).to_have_count(0)
    groups = evidence.locator("dl > div")
    required = groups.filter(has=page.get_by_text("Required", exact=True))
    expect(required).to_contain_text("In resume text: kubernetes")
    expect(required).to_contain_text("Not found in resume text: python")
    preferred = groups.filter(has=page.get_by_text("Preferred", exact=True))
    expect(preferred).to_contain_text("In resume text: c++")
    expect(preferred).to_contain_text("Not found in resume text: postgresql")
    expect(groups.filter(has_text="Other mentions")).to_contain_text("django, java, rust")
    expect(evidence.locator(".resume-suggestion")).to_contain_text("Line 2 of your extracted text mentions k8s")
    expect(page.locator("#skillEvidence")).to_contain_text("mentioned literally: c++, python")
    page.locator("#prepGap").select_option(label="python")
    expect(page.locator("#prepGapAdvice")).to_contain_text("You marked python as a gap")
    check = evidence.locator(".experience-check")
    expect(check).to_contain_text("unknown")
    check.locator("input").fill("2")
    expect(check).to_contain_text("Self-reported gap: 2 versus 5 years")
    check.locator("input").fill("5")
    expect(check).to_contain_text("meets this time threshold only")
    assert page.locator("#s-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    expect(draft).to_have_value(original)
    draft.fill("PRIVATE_DRAFT_ONLY")
    page.locator("#prepDescription").clear()
    expect(evidence).to_contain_text("No description snippet available")
    expect(check).to_have_count(0)
    expect(page.locator("#skillEvidence")).to_contain_text("Not evidenced in available text: c++, go, python")
    assert page.evaluate("window.clipboardCalls") == []
    page.locator("#copyPrep").click()
    assert page.evaluate("window.clipboardCalls") == ["PRIVATE_DRAFT_ONLY"]
    page.keyboard.press("Escape")
    expect(page.locator("#prepDraft, #prepDescription")).to_have_count(0)
    state = page.evaluate("""async () => JSON.stringify([localStorage, sessionStorage, history.state,
        (await import('/static/js/core.js')).S.loadedJobs])""")
    for marker in ("SYNTHETIC_RESUME_ONLY", "PRIVATE_JOB_ONLY", "PRIVATE_DRAFT_ONLY"):
        assert marker not in state and marker not in str(traffic)


def test_scanner_snippet_groups_preserve_semicolon_items_and_only_required_minimum(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    snippet = (
        "Our company builds … | Required: 3+ years of experience building backend services; "
        "Fluent Python and PostgreSQL. Preferred: Experience: 2 years with Kafka; Redis."
    )
    open_detail(page, [listing("grouped", "Engineer", description_snippet=snippet)])
    page.locator("#prepareFromDetail").click()
    evidence = page.locator("#prepEvidence")
    expect(evidence.locator("dt")).to_have_text(["Required", "Preferred"])
    expect(evidence.locator("dd:first-of-type")).to_have_text(["backend, postgresql, python", "kafka, redis"])
    expect(evidence.locator(".experience-check")).to_have_count(2)
    expect(evidence.locator("[data-min-years]")).to_have_attribute("data-min-years", "3")
    expect(evidence.locator(".experience-check").last).to_contain_text("Preferred: Experience: 2 years with Kafka")

    page.locator("#prepDescription").fill(
        "Required: 4–6 YOE in distributed systems; Go & Rust; Java or SQL; Python not required. "
        "Preferred: Rust; Redis. Experience: 5 years with Kafka; minimum of 2 years with Docker."
    )
    expect(evidence.locator("dd:first-of-type")).to_have_text([
        "distributed systems, go", "redis", "docker, java, kafka, python, rust, sql",
    ])
    expect(evidence.locator(".experience-check").first).to_contain_text("4–6 YOE")
    expect(evidence.locator("[data-min-years]")).to_have_count(0)


def test_unmarked_conflicting_and_alternative_clauses_are_not_must_haves(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    open_detail(page, [listing("c", "Go Engineer", description_snippet=(
        "Our team uses Python. SQL required. SQL preferred. Rust is not required. "
        "Java or C++ required. Preferred: Kubernetes. Required: 3-5 years of experience."
    ))])
    page.locator("#prepareFromDetail").click()
    evidence = page.locator("#prepEvidence")
    expect(evidence.locator("dt")).to_have_text(["Preferred", "Other mentions"])
    expect(evidence.locator("dd").last).to_have_text("c++, go, java, python, rust, sql")
    expect(evidence).not_to_contain_text("Not found in resume")
    expect(evidence.locator(".experience-check")).to_contain_text("3-5 years")
    expect(evidence.locator("[data-min-years]")).to_have_count(0)
    expect(evidence.locator(".resume-suggestion")).to_have_count(0)


def test_scout_recommendations_and_alternatives_respect_checked_preferences(browser_app):
    page, requests = browser_app
    guest.open_app(page)
    jobs = [
        listing("base", "Storage Engineer"), listing("django", "Django Engineer"),
        listing("best", "Go Engineer", location="Remote (US)"),
        listing("also", "Go Services Engineer"), listing("third", "Go Systems Engineer"),
        listing("fourth", "Go Test Engineer"), listing("excluded", "Go Engineer Intern"),
        listing("unverified", "Remote Go Engineer", scout_source_verified=False),
        listing("hidden", "Storage Go Engineer", location="Remote"),
        listing("applied", "Go Storage Engineer", location="Remote"),
        listing("later", "Go Platform Engineer", location="Remote"),
    ]
    page.route("**/api/scout/snapshot", lambda route: route.fulfill(json={
        "items": jobs, "observed_at": "2026-01-01T00:00:00Z", "total": len(jobs),
    }))
    page.evaluate("""key => localStorage.setItem(key, JSON.stringify({
        hidden: {status:'SKIPPED'}, applied: {status:'APPLIED'},
        later: {status:'INTERVIEWING', applicationEvidence: {applied: true}}
    }))""", guest.TRACKER_KEY)
    page.get_by_role("button", name="Career scout").click()
    page.get_by_label("Required phrases").fill("engineer")
    page.get_by_label("Preferred phrases").fill("go, remote, private-preference")
    page.get_by_label("Excluded phrases").fill("intern")
    page.get_by_role("button", name="Save goal").click()
    expect(page.locator(".scout-pick")).to_have_count(3)
    expect(page.locator('[data-job="best"] .scout-pick')).to_contain_text("go, remote")
    expect(page.locator('[data-job="best"]')).to_contain_text("Preferred but not confirmed: private-preference")
    expect(page.locator(':is([data-job="applied"], [data-job="django"]) .scout-pick')).to_have_count(0)
    expect(page.locator('[data-job="later"] .scout-pick')).to_have_count(0)
    page.locator('[data-job="base"]').get_by_role("button", name="Date evidence").click()
    alternatives = page.locator(".related-roles [data-related-role]")
    expect(alternatives).to_have_count(3)
    assert alternatives.evaluate_all("els => els.map(el => el.dataset.relatedRole)") == ["best", "also", "third"]
    expect(page.locator(".related-roles")).to_contain_text("Also matches your preferences: go, remote")
    alternatives.first.click()
    expect(page.locator("#s-title")).to_have_text("Go Engineer")
    assert not any("private-preference" in url for url in requests)


def test_similar_roles_need_real_role_evidence_and_a_current_distinct_listing(browser_app):
    page, _ = browser_app
    guest.open_app(page)
    open_detail(page, [
        listing("here", "Storage Engineer", description_snippet="Operate Kubernetes."),
        listing("alias", "Platform Engineer", description_snippet="Build tools for k8s."),
        listing("metadata", "Engineer", domain="Storage", company_name="Kubernetes"),
        listing("negated", "Systems Engineer", description_snippet="Kubernetes is not required."),
        listing("copy", "storage engineer"), listing("old", "Storage Engineer II", source_retained=1),
        listing("failed", "Storage Engineer III", source_health_ok=0),
        listing("unknown", "Storage Engineer IV", last_seen_at=None, source_last_checked_at=None),
    ])
    expect(page.locator(".related-roles [data-related-role]")).to_have_text("Platform Engineer · Tech")
    expect(page.locator(".related-roles")).to_contain_text("In both roles: kubernetes")
