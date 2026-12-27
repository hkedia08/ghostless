"""Opening filters and local scans using synthetic SQLite observations and no network."""

import asyncio
import csv
import io
import json
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import datetime
from email.utils import parsedate_to_datetime
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from jobos import db, discovery, scanner, seo, server
from jobos.saas.routes import Runtime

FIRST = "2025-04-01T00:00:00Z"
LAST = "2025-04-02T00:00:00Z"
CHECK = "2025-04-03T00:00:00Z"
SALARY = "USD 81000-87000 per year"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "discovery.db"))
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DEMO", "0")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("SAAS_ENABLED", "0")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://ghostless.test")
    monkeypatch.setattr(db, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(server.saas, "RUNTIME", Runtime())
    monkeypatch.setattr(seo, "_SNAPSHOT", None)
    monkeypatch.setitem(server.LIVE_INDEX_STATE, "running", False)
    db.init_db()
    with closing(db.get_conn()) as conn, conn:
        conn.executemany(
            "INSERT INTO companies(name,norm_name,tier,domain,comp_band,ats_type,last_checked_at) "
            "VALUES (?,lower(?),'Tech',?,?,'ashby',?)",
            [(name, name, domain, SALARY, LAST) for name, domain in (
                ("Acme", "Financial Services"), ("Stra\u00dfe Labs", "Cloud & Security"), ("Other", None),
            )],
        )
    with closing(TestClient(server.app, headers={"User-Agent": "Googlebot"})) as http:
        yield http


def add(key, **fields):
    job = {
        "job_hash": key, "company_name": "Acme", "tier": "Tech", "title": "Software Engineer",
        "url": f"https://jobs.example.test/{key}?ref=ats&src=direct", "location": "Pune", "region": "India",
        "fit_score": 80, "first_seen_at": FIRST, "last_seen_at": LAST, "date_known": 0, "freshness_tier": "UNKNOWN",
        **fields,
    }
    with closing(db.get_conn()) as conn, conn:
        conn.execute(f"INSERT INTO jobs ({','.join(job)}) VALUES ({','.join('?' for _ in job)})", tuple(job.values()))


def matches(client, **params):
    response = client.get("/api/jobs", params=params)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["total"] == len(result["items"])
    return {job["job_hash"] for job in result["items"]}


@pytest.fixture
def local_scan(client, monkeypatch):
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "0")
    monkeypatch.setattr(scanner, "_load_scoring_prefs", dict)
    config = [{"type": "greenhouse", "url": "https://jobs.example.test/board"}]
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE companies SET ats_type='greenhouse', ats_configs_json=? WHERE name='Acme'",
                     (json.dumps(config),))

    def scan(stamp, listings):
        async def fetch(_client, _hosts, _sem, company, cfg, _policy):
            payload = {"jobs": [
                {"title": "Software Engineer", "location": {"name": place}, "absolute_url": url}
                for place, url in listings
            ]}
            return company["name"], cfg, scanner.parse_jobs_from_response("greenhouse", cfg, payload, 200, strict=True), True

        monkeypatch.setattr(scanner, "fetch_feed", fetch)
        monkeypatch.setattr(scanner, "utc_now", lambda: stamp)
        return asyncio.run(scanner.run_full_scan())

    return scan


def test_scanner_greenhouse_query_ids_keep_listing_pairs(client, local_scan):
    path = "https://jobs.example.test/careers"
    first = [("Pune", path + "?gh_jid=101"), ("Delhi", path + "?gh_jid=102")]
    later = [("Delhi", path + "?ref=updated&gh_jid=102"), ("Pune", path + "?gh_jid=101&ref=updated")]
    for stamp, listings, new in ((FIRST, first, 2), (LAST, later, 0)):
        assert local_scan(stamp, listings)["new_jobs"] == new
        result = client.get("/api/jobs?one_per_company=false").json()
        assert result["total"] == 2
        assert {(job["location"], job["url"]) for job in result["items"]} == set(listings)


def test_scanner_preserves_legacy_saved_greenhouse_id(client, local_scan):
    path = "https://jobs.example.test/careers"
    legacy = scanner.make_job_hash("Acme", "Software Engineer", path)
    add(legacy, url=path + "?gh_jid=101", status="SAVED", ats_type="greenhouse")
    listings = [("Delhi", path + "?gh_jid=102"), ("Pune", path + "?gh_jid=101")]
    assert local_scan(CHECK, listings)["new_jobs"] == 1
    [saved] = client.get("/api/jobs?status=SAVED").json()["items"]
    assert saved["job_hash"] == legacy and (saved["location"], saved["url"]) == listings[1]
    [new] = client.get("/api/jobs").json()["items"]
    assert (new["location"], new["url"]) == listings[0]


def test_scanner_reopens_only_automatically_closed_jobs(client, local_scan):
    statuses = {f"https://jobs.example.test/jobs/{i}": status
                for i, status in enumerate(("NEW", "SAVED", "APPLIED", "SKIPPED"), 1)}
    listings = [("Pune", url) for url in statuses]
    assert local_scan(FIRST, listings)["new_jobs"] == 4
    with closing(db.get_conn()) as conn, conn:
        conn.executemany("UPDATE jobs SET status=? WHERE url=?", [(status, url) for url, status in statuses.items()])
    assert local_scan(LAST, [])["closed_expired"] == 1
    assert not matches(client)
    assert local_scan(CHECK, listings)["new_jobs"] == 0
    jobs = client.get("/api/jobs?status=ALL").json()["items"]
    assert {job["url"]: job["status"] for job in jobs} == statuses
    assert all(job["first_seen_at"] == FIRST and job["last_seen_at"] == CHECK for job in jobs)


@pytest.mark.parametrize("location,region", [
    ("Pune, India / Chicago, IL", "India"), ("Remote (US)", "Remote"), ("Remote (U.S.)", "Remote"),
])
def test_us_filter_agrees_with_regional_hub_and_rss(client, location, region):
    from jobos import mcp_server

    add("us", location=location, region=region)
    add("swiss", location="Lausanne, Switzerland", region="Europe")
    seo.rebuild_seo_snapshot()
    params = {"loc": "us", "freshness": "no_ghost"}
    [job] = client.get("/api/jobs", params=params).json()["items"]
    assert job["job_hash"] == "us"
    hub = client.get("/api/jobs/hubs/us").json()
    assert hub["total_open"] == 1 and [item["url"] for item in hub["jobs"]] == [job["url"]]
    feed = ET.fromstring(client.get("/api/feed.xml", params=params).content)
    assert [link.text for link in feed.findall("./channel/item/link")] == [job["url"]]
    assert not matches(client, loc="us", q="Lausanne")
    assert [j["job_hash"] for j in mcp_server.tool_search_fresh_jobs({"location": "us"})["jobs"]] == ["us"]
    assert scanner.classify_region(location) == ("India" if region == "India" else "US")


def test_distributed_systems_is_not_a_work_mode(client):
    title = "Distributed Systems Engineer"
    for key, location, expected in (
        ("office", "London", "On-site"), ("hybrid", "London (Hybrid)", "Hybrid"),
        ("remote", "London (Remote)", "Remote"), ("distributed", "Distributed", "Remote"),
    ):
        mode = scanner.score_public_job({}, title, location, "greenhouse")[3]
        assert mode == scanner.score_job({}, title, location, "greenhouse", prefs={})[3] == expected
        add(key, title=title, location=location, region=scanner.classify_region(location), work_mode=mode)
    assert matches(client, loc="remote") == {"remote", "distributed"}
    seo.rebuild_seo_snapshot()
    hub = client.get("/api/jobs/hubs/remote").json()
    assert hub["total_open"] == 2 and {urlsplit(j["url"]).path for j in hub["jobs"]} == {"/remote", "/distributed"}


def test_grouped_company_sort_orders_openings_and_csv(client):
    with closing(db.get_conn()) as conn, conn:
        conn.executemany("INSERT INTO companies(name,norm_name,tier,last_checked_at) VALUES (?,lower(?),'Tech',?)",
                         [(name, name, LAST) for name in ("Alpha", "Zulu")])
    add("alpha", company_name="Alpha", fit_score=70)
    add("second", company_name="Alpha", fit_score=65)
    add("zulu", company_name="Zulu", fit_score=90)
    for sort, expected in (("company", ["Alpha", "Zulu"]), ("score", ["Zulu", "Alpha"])):
        params = {"one_per_company": True, "sort": sort}
        jobs = client.get("/api/jobs", params=params).json()["items"]
        assert [job["company_name"] for job in jobs] == expected
        assert {job["job_hash"] for job in jobs} == {"alpha", "zulu"}
        rows = csv.DictReader(io.StringIO(client.get("/api/export/csv", params=params).text))
        assert [row["company"] for row in rows] == expected


def test_fresh_discovery_uses_observed_rows_before_ranking_counting_and_paging(client):
    from jobos import mcp_server

    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE companies SET ats_type='smartrecruiters', check_status='partial', health_ok=0,"
                     " truncated=1, jobs_found=11 WHERE name='Acme'")
        conn.execute("UPDATE companies SET check_status='failed', health_ok=0, fail_streak=1 WHERE name='Other'")
    evidence = dict(title="Software Engineer Intern", first_published_at=FIRST, date_known=1,
                    freshness_tier="FRESH", days_open=1)
    for i in range(11):
        add(f"seen{i}", window_seen=1, fit_score=80-i, **evidence)
    add("missed", window_seen=0, fit_score=99, **evidence)
    add("tied", window_seen=None, fit_score=98, **evidence)
    add("failed", company_name="Other", fit_score=100, **{**evidence, "days_open": 0})
    add("complete", company_name="Stra\u00dfe Labs", fit_score=65, **evidence)
    base = {"q": "intern", "loc": "india", "sort": "freshest"}
    params = {**base, "freshness": "fresh_72h"}
    expected = {f"seen{i}" for i in range(11)} | {"complete"}
    for freshness in ("1d", "3d", "fresh", "fresh_72h", "7d"):
        assert matches(client, **base, freshness=freshness) == expected
    page = client.get("/api/jobs", params={**params, "page_size": 10, "page": 2}).json()
    assert page["total"] == 12 and [j["job_hash"] for j in page["items"]] == ["seen10", "complete"]
    grouped = {**params, "one_per_company": True}
    assert matches(client, **grouped) == {"seen0", "complete"}
    exported = client.get("/api/export/csv", params={**grouped, "limit": 1})
    assert exported.headers["x-export-total"] == "2" and exported.headers["x-export-truncated"] == "true"
    [record] = csv.DictReader(io.StringIO(exported.text))
    assert "/seen0?" in record["url"] and record["observed_in_latest_check"] == "1"
    unfiltered = client.get("/api/export/csv", params={**base, "one_per_company": True})
    rows = list(csv.DictReader(io.StringIO(unfiltered.text)))
    assert [r["observed_in_latest_check"] for r in rows] == ["1", "1", "0"]
    assert rows[-1]["last_seen_at"] == LAST and rows[-1]["freshness_tier"] == "FRESH"
    result = mcp_server.tool_search_fresh_jobs({"query": "intern", "location": "india", "freshness": "fresh_72h"})
    assert result["total_matches"] == 12 and {j["job_hash"] for j in result["jobs"]} == expected
    for sort in ("freshest", "newest", "score"):
        rows = client.get("/api/jobs", params={**base, "sort": sort, "one_per_company": True}).json()["items"]
        assert [j["job_hash"] for j in rows] == ["seen0", "complete", "failed"]
    assert matches(client, **base) == expected | {"missed", "tied", "failed"}


def test_fresh_filters_reject_unproven_checks_and_preserve_the_age_tier_exception(client):
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE companies SET last_checked_at=NULL WHERE name='Other'")
        conn.execute("UPDATE companies SET last_checked_at='2025-02-30T00:00:00Z' WHERE name='Stra\u00dfe Labs'")
    evidence = dict(first_published_at=FIRST, date_known=1, freshness_tier="FRESH", days_open=1)
    add("never-checked", company_name="Other", **evidence)
    add("future", last_seen_at="2999-01-01T00:00:00Z", **evidence)
    add("invalid", company_name="Stra\u00dfe Labs", last_seen_at="2025-02-30T00:00:00Z", **evidence)
    add("older-week", last_seen_at=FIRST, date_known=1, freshness_tier="ACTIVE", days_open=6)
    add("edited", first_published_at=FIRST, date_known=1, freshness_tier="ACTIVE", days_open=1, repost_count=1)
    add("unknown")
    assert not matches(client, freshness="fresh_72h")
    assert matches(client, freshness="7d") == matches(client, freshness="1d") == {"edited"}
    assert matches(client) == {"never-checked", "future", "invalid", "edited", "unknown", "older-week"}
    health = client.get("/api/stats/live").json()
    assert health["fresh_72h_jobs"] == 0 and health["fresh_jobs"] == 1
    report = seo.rebuild_seo_snapshot().report
    assert (report.fresh_72h_count, report.unconfirmed_recent_count, report.unknown_count) == (1, 4, 1)
    assert report.total_roles == 6 and not report.active_count
    assert not any(p.board_count or p.median_days_open is not None for p in report.platforms)


def test_required_experience_beats_preferred_experience(client):
    add("both", description_snippet="Preferred experience: 6+ years. Required: 2+ years of experience.")
    add("inline", description_snippet="Preferred experience: 6+ years; Required experience: 2+ years.")
    add("only", description_snippet="Preferred experience: 6+ years.")
    add("plain", description_snippet="Preferred experience 6+ years.")
    assert matches(client, experience="2-4") == {"both", "inline"}
    assert matches(client, experience="6+") == set()


def test_experience_buckets_use_only_the_stated_lower_endpoint(client):
    add("zero", title="Software Engineer (0\u20132 yrs)")
    add("one", description_snippet="Minimum 1.5 years' experience.")
    add("two", description_snippet="Experience required: 2 to 4 years.")
    add("three", title="Engineer - 3+ years of software engineering experience")
    add("four", description_snippet="4-6 years of relevant work experience.")
    add("five", description_snippet="5 yrs exp.")
    add("six", title="Developer (6+ YOE)")
    add("eight", description_snippet="8+ years of professional experience")
    add("seniority", title="Senior Engineer II, 2025", description_snippet="4-year degree. We launched 6 years ago.")
    add("term", title="Developer - contract (2-4 years)", description_snippet="A term of 2 years. Experience in SQL.")
    add("company", description_snippet="Our company has 20 years of experience in fintech.")
    add("upper", description_snippet="Up to 4 years of experience")
    add("preferred", description_snippet="2 years of experience preferred")
    add("reversed", description_snippet="6-3 years of experience")
    assert matches(client, experience="0-2") == {"zero", "one"}
    assert matches(client, experience="2-4") == {"two", "three"}
    assert matches(client, experience="4-6") == {"four", "five"}
    assert matches(client, experience="6+") == {"six", "eight"}


def test_preferred_group_never_supplies_the_minimum(client):
    add("only", description_snippet="Preferred: Python; 6+ years of experience")
    add("nested", description_snippet="Required: SQL. Preferred: Python; Experience: 6 years with Kafka.")
    add("long", description_snippet="Intro | Preferred: " + "Python; " * 12 + "6+ YOE.")
    add("required", description_snippet="Required: 2+ years of experience. Preferred: Python; 6+ YOE.")
    add("later", description_snippet="Preferred: Python; 6+ YOE. Experience: 4 years of experience.")
    assert matches(client, experience="6+") == set()
    assert matches(client, experience="2-4") == {"required"}
    assert matches(client, experience="4-6") == {"later"}


def test_annual_salary_overlap_in_major_units_includes_touching_endpoints(client):
    for key, text in {
        "usd": SALARY, "equity": SALARY + " + equity", "gbp": "Annual base salary: \u00a381,000-\u00a387,000",
        "eur": "EUR 81K to 87K/year", "lpa": "INR 12-18 LPA", "lakh": "\u20b912.5\u201318 lakh per annum",
        "inr": "INR 12,00,000 - 18,00,000 annually", "timing": "USD 81000-87000", "hourly": "USD 81-87/hr",
        "monthly": "USD 81000-87000 per month", "ambiguous": "$81000-$87000/year", "mixed": "USD 81K-EUR 87K/year",
        "stipend": "Stipend: USD 81000-87000 per year", "bonus": "USD 81000-87000 per year + USD 5000 bonus",
        "reversed": "USD 87000-81000/year", "missing": None, "malformed": "USD 81,0-87000 per year",
    }.items():
        add(key, salary_text=text, description_snippet="A budget of USD 81000-87000 per year.")
    assert matches(client, salary_currency="USD", salary_min=87000) == {"usd", "equity"}
    assert matches(client, salary_currency="USD", salary_max=81000) == {"usd", "equity"}
    assert matches(client, salary_currency="USD", salary_min=0, salary_max=80999) == set()
    assert matches(client, salary_currency="USD", salary_min=87001) == set()
    assert matches(client, salary_currency="EUR", salary_min=82000, salary_max=82000) == {"eur"}
    assert matches(client, salary_currency="GBP", salary_max=90000) == {"gbp"}
    assert matches(client, salary_currency="INR", salary_max=1_249_999) == {"lpa", "inr"}
    assert matches(client, salary_currency="INR", salary_min=1_800_000) == {"lpa", "lakh", "inr"}


def test_normalized_pay_extras_never_change_the_disclosed_endpoints(client):
    valid = set()
    for size in range(4):
        for labels in permutations(("equity", "bonus", "commission"), size):
            key = "-".join(labels) or "base"
            valid.add(key)
            add(key, salary_text=" + ".join((SALARY, *labels)))
    for i, text in enumerate((
        SALARY + " + bonus + bonus", SALARY + " + commission USD 5000", SALARY + " + equity + relocation",
        "USD 81000- per year", "USD -87000 per year", "Up to USD 87000 per year", "USD 81000+ per year",
        "USD 87000 per year + USD 5000 bonus", "USD 87000 per year estimated", "USD 87K per year",
    )):
        add(f"invalid{i}", salary_text=text)
    assert matches(client, salary_currency="USD", salary_min=0) == valid
    assert matches(client, salary_currency="USD", salary_max=81000) == valid
    assert matches(client, salary_currency="USD", salary_min=87000) == valid
    assert matches(client, salary_currency="USD", salary_min=87001) == set()


def test_normalized_fixed_salary_is_a_single_point(client):
    add("fixed", salary_text="INR 1200000 per year")
    add("extras", salary_text="INR 1200000 per year + commission + equity")
    add("other", salary_text="EUR 1200000 per year")
    assert matches(client, salary_currency="INR", salary_min=1_200_000, salary_max=1_200_000) == {"fixed", "extras"}
    assert matches(client, salary_currency="INR", salary_max=1_199_999) == set()
    assert matches(client, salary_currency="INR", salary_min=1_200_001) == set()


def test_exclusions_are_casefolded_literal_substrings_in_their_own_fields(client):
    add("a", title="C++ Engineer", description_snippet="100%_remote")
    add("b", company_name="Stra\u00dfe Labs", title="C Engineer", description_snippet="100X_remote")
    add("c", company_name="Other", title="Acme Engineer", department="Cloud & Security", description_snippet=None)
    assert matches(client, exclude_companies=" AcMe, STRASSE ") == {"c"}
    assert matches(client, exclude_industries="cloud & SECURITY") == {"a", "c"}
    assert matches(client, exclude_keywords="missing,100%_REMOTE") == {"b", "c"}
    assert matches(client, exclude_keywords="c++, AcME") == {"b"}
    assert matches(client, exclude_keywords=".*,^C,[ab],Cloud & Security") == {"a", "b", "c"}
    assert matches(client, exclude_companies="acme", exclude_industries="Cloud", exclude_keywords="engineer") == set()


def test_indexed_after_is_strict_and_never_uses_publication_or_the_latest_attempt(client):
    cutoff = "2025-04-01T00:00:00.123456Z"
    add("equal", first_seen_at="2025-04-01T05:30:00.123456+05:30")
    add("old", first_published_at=LAST, updated_at=LAST)
    add("new", first_seen_at="2025-04-01T00:00:00.123457Z", is_new_this_run=0, updated_at=LAST)
    for i, bad in enumerate(("", "2025-04-02", "2025-04-02T00:00:00", "2025-04-31T00:00:00Z", "2999-01-01T00:00:00Z")):
        add(f"unknown{i}", first_seen_at=bad)
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE companies SET health_ok=0, fail_streak=1, last_checked_at=?", (CHECK,))
    params = {"indexed_after": cutoff}
    assert matches(client, **params) == {"new"}
    [job] = client.get("/api/jobs", params=params).json()["items"]
    assert not job["first_published_at"] and job["source_retained"] == 1
    assert job["last_seen_at"] == LAST and job["source_last_checked_at"] == CHECK
    [item] = ET.fromstring(client.get("/api/feed.xml", params=params).content).findall("./channel/item")
    assert item.findtext("link") == job["url"] and item.findtext("category") == "UNCONFIRMED"
    assert item.find("pubDate") is None


def test_filters_precede_grouping_counts_pages_csv_and_rss_deduplication(client):
    published = "2025-03-30T09:00:00Z"
    evidence = {
        "salary_text": SALARY, "description_snippet": "6+ years of experience", "title": "=Software Engineer",
        "first_published_at": published, "date_known": 1, "freshness_tier": "FRESH", "days_open": 3,
    }
    for i in range(11):
        add(f"good{i}", fit_score=90 - i, **evidence)
    add("winner", fit_score=99, **(evidence | {"description_snippet": "6+ years of experience with C++"}))
    add("junior", fit_score=99, **(evidence | {"description_snippet": "4+ years of experience"}))
    add("higher", fit_score=99, **(evidence | {"salary_text": "USD 88000-95000 per year"}))
    add("prior", fit_score=99, first_seen_at="2025-03-31T23:59:59Z", **evidence)
    add("other", fit_score=99, company_name="Other", **evidence)
    add("cloud", fit_score=99, company_name="Stra\u00dfe Labs", **evidence)
    add("expired", fit_score=99, inventory_visible=0, **evidence)
    add("example", fit_score=99, url="https://example.com/demo-jobs/1", **evidence)
    params = {
        "q": "engineer", "loc": "india", "freshness": "", "experience": "6+", "salary_min": "0",
        "salary_max": "83000", "salary_currency": "USD", "exclude_companies": "other", "exclude_keywords": "C++, .NET",
        "exclude_industries": "cloud & security", "indexed_after": "2025-03-31T23:59:59+00:00",
    }
    page = client.get("/api/jobs", params={**params, "page_size": 10, "page": 2}).json()
    assert page["total"] == 11 and [row["job_hash"] for row in page["items"]] == ["good10"]
    grouped = {**params, "one_per_company": True}
    assert matches(client, **grouped) == {"good0"}
    assert len(matches(client, **grouped, company="Acme")) == 11
    exported = client.get("/api/export/csv", params={**params, "limit": 1})
    assert exported.headers["x-export-total"] == "11" and exported.headers["x-export-truncated"] == "true"
    [record] = csv.DictReader(io.StringIO(exported.text))
    assert record["title"] == "'=Software Engineer" and record["url"].endswith("/good0?ref=ats&src=direct")
    assert client.get("/api/export/csv", params=grouped).headers["x-export-total"] == "1"
    feed = client.get("/api/feed.xml", params={**params, "limit": 2, "unrelated": "private-marker"})
    root = ET.fromstring(feed.content)
    [item] = root.findall("./channel/item")
    assert item.findtext("link") == record["url"]
    assert parsedate_to_datetime(item.findtext("pubDate")) == datetime.fromisoformat(published)
    self_url = root.find("./channel/{http://www.w3.org/2005/Atom}link").attrib["href"]
    assert parse_qs(urlsplit(self_url).query, keep_blank_values=True) == {k: [v] for k, v in {**params, "limit": "2"}.items()}
    assert "private-marker" not in feed.text


def test_discovery_callbacks_are_opt_in_and_results_are_cached_by_filter(client, monkeypatch):
    add("junior", title="Developer (1-2 yrs)", salary_text=SALARY)
    add("senior", title="Developer (6+ yrs)", salary_text="EUR 81000-87000 per year")
    seo.rebuild_seo_snapshot()
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: 60))
    years, pay = Mock(wraps=discovery.experience_band), Mock(wraps=discovery.salary_matches)
    monkeypatch.setattr(discovery, "experience_band", years)
    monkeypatch.setattr(discovery, "salary_matches", pay)
    assert matches(client) == {"junior", "senior"}
    assert not years.called and not pay.called
    assert matches(client, experience="6+") == {"senior"}
    assert matches(client, experience="6+") == {"senior"}
    assert years.call_count == 2 and not pay.called
    assert matches(client, experience="0-2") == {"junior"}
    assert matches(client, salary_currency="USD", salary_min=0) == {"junior"}
    assert matches(client, salary_currency="EUR", salary_min=0) == {"senior"}
    assert matches(client, exclude_keywords="developer") == set()
    assert matches(client, exclude_companies="developer") == {"junior", "senior"}
    assert matches(client, indexed_after=FIRST) == set()
    assert matches(client, indexed_after="2025-03-31T23:59:59Z") == {"junior", "senior"}


@pytest.mark.parametrize("path", ["/api/jobs", "/api/export/csv", "/api/feed.xml"])
def test_discovery_limits_reject_instead_of_truncating(client, path):
    for params in (
        {"experience": "3-6"}, {"salary_min": "1"}, {"salary_currency": "CAD", "salary_max": 2},
        {"salary_currency": "USD", "salary_min": "1.0"}, {"salary_currency": "GBP", "salary_min": 2, "salary_max": 1},
        {"exclude_companies": ",".join(["x"] * 11)}, {"exclude_keywords": "x" * 81},
        {"exclude_industries": ",".join(["x" * 80] * 4 + ["y" * 77])}, {"indexed_after": "2025-04-01T12:00:00"},
    ):
        assert client.get(path, params=params).status_code == 422, params
    valid = {"exclude_keywords": ",".join(["x" * 80] * 4 + ["y" * 76]), "exclude_companies": ",".join(["x"] * 10)}
    assert client.get(path, params=valid).status_code == 200
