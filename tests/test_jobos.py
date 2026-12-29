"""Focused unit & API tests for JobOS scoring, demo seeder, diagnostics, and FastAPI endpoints."""

from __future__ import annotations

import json
import sqlite3
from collections import OrderedDict
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobos import server
from jobos.db import active_db_path, get_conn
from jobos.demo_seed import seed_demo_db
from jobos.doctor import run_doctor
from jobos.scanner import STUDENT_ROLE, is_tech_student, parse_jobs_from_response, score_job, search_match, search_terms, tech_priority
from jobos.server import app
from storage_fixtures import live_env as live_env


@pytest.fixture()
def demo_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Isolated FastAPI client backed by a fresh temp SQLite DB with synthetic data."""
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "test_jobos.db"))
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_DEMO", "1")
    monkeypatch.delenv("JOBOS_LIVE_INDEX", raising=False)
    monkeypatch.setenv("JOBOS_DEMO_SESSIONS_DIR", str(tmp_path / "sessions"))
    seed_demo_db()
    with TestClient(app) as client:
        yield client


def test_demo_omits_guest_email_forms_including_company_template_and_receipt(demo_client, monkeypatch):
    monkeypatch.setattr(server.checker, "_cache", OrderedDict())
    monkeypatch.setattr(server.checker, "_fetch", lambda _: {"id": 68042, "title": "Example engineer"})
    for path in ("/", "/ghost-index", "/check/greenhouse/stripe/68042"):
        response = demo_client.get(path)
        assert response.status_code == 200
        assert 'class="alert-form"' not in response.text and "Alert me free" not in response.text


def test_scout_snapshot_order_cap_and_equal_count_refresh(demo_client, monkeypatch):
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    conn = get_conn()
    conn.execute("DELETE FROM jobs")
    conn.execute("UPDATE companies SET health_ok=1, last_checked_at='2024-01-03T00:00:00Z' WHERE name='Stripe'")
    conn.executemany(
        """INSERT INTO jobs (job_hash, company_name, tier, title, url, first_seen_at, last_seen_at)
           VALUES (?, 'Stripe', 'Tier 1', 'Engineer', 'https://example.org/job', ?, '2024-01-02T00:00:00Z')""",
        [(f"fixture-{i:04}", "2024-01-02T00:00:00Z" if i > 0 else "2024-01-01T00:00:00Z") for i in range(1001)],
    )
    conn.commit()
    conn.close()
    refreshed = False

    class RefreshAfterCount(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            cursor = super().execute(sql, parameters)
            nonlocal refreshed
            if sql.startswith("SELECT COUNT(*) FROM jobs j") and not refreshed:
                refreshed = True
                writer = get_conn()
                writer.execute("UPDATE jobs SET job_hash='replacement', first_seen_at='2024-01-03T00:00:00Z' WHERE job_hash='fixture-0001'")
                writer.execute("UPDATE companies SET health_ok=0 WHERE name='Stripe'")
                writer.commit()
                writer.close()
            return cursor

    def scout_conn():
        conn = sqlite3.connect(active_db_path(), factory=RefreshAfterCount)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(server, "get_conn", scout_conn)
    first = demo_client.get("/api/scout/snapshot").json()
    assert refreshed and first["total"] == 1001
    assert [row["job_hash"] for row in first["items"]] == [f"fixture-{i:04}" for i in range(1, 1001)]
    assert all(row["scout_source_verified"] for row in first["items"])
    second = demo_client.get("/api/scout/snapshot").json()
    assert second["total"] == first["total"]
    assert second["items"][0]["job_hash"] == "replacement"
    assert not any(row["scout_source_verified"] for row in second["items"])


@pytest.mark.parametrize("stamp", [
    "", "invalid", "2024-02-31T00:00:00Z", "2024-03-01", "2999-01-01T00:00:00Z", "2024-03-01T00:00:00+00:60",
])
def test_scout_snapshot_rejects_unproven_source_timestamp(demo_client, monkeypatch, stamp):
    assert demo_client.get("/api/scout/snapshot").status_code == 404
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    conn = get_conn()
    conn.execute("UPDATE jobs SET url='https://example.org/job', last_seen_at='2024-01-01T00:00:00Z' WHERE company_name='Stripe'")
    conn.execute("UPDATE companies SET health_ok=1, last_checked_at=? WHERE name='Stripe'", (stamp,))
    conn.commit()
    snapshot = demo_client.get("/api/scout/snapshot").json()
    assert snapshot["items"]
    assert not any(row["scout_source_verified"] for row in snapshot["items"])
    conn.execute("UPDATE companies SET last_checked_at='2024-03-01T00:00:00Z' WHERE name='Stripe'")
    conn.commit()
    conn.close()
    assert all(row["scout_source_verified"] for row in demo_client.get("/api/scout/snapshot").json()["items"])


@pytest.mark.parametrize("place,expected", [
    ("India (Remote)", "India (Remote)"), ("REMOTE - India", "REMOTE - India"),
    ("Delhi (Hybrid) (Hybrid)", "Delhi (Hybrid)"), ("Pune", "Pune (Remote)"),
])
def test_provider_remote_hint_is_not_appended_twice(place, expected):
    source = {"title": "Engineer", "location": place, "jobUrl": "https://jobs.example.test/1", "isRemote": True}
    [job] = parse_jobs_from_response("ashby", {}, json.dumps({"jobs": [source]}), 200, strict=True)
    assert job["location"] == expected


def test_missing_greenhouse_place_is_unspecified():
    source = {"title": "Engineer", "location": {"name": " N/A "}, "absolute_url": "https://jobs.example.test/1"}
    [job] = parse_jobs_from_response("greenhouse", {}, json.dumps({"jobs": [source]}), 200, strict=True)
    assert job["location"] == "Unspecified"


def test_score_job_default_swe_and_ghost_penalty() -> None:
    company = {"tier": "Tier 1 - FAANG", "conns": 2, "recs": 1}
    fresh_score, fresh_label, lane, mode, reasons = score_job(
        company, "Senior Backend Software Engineer", "Bengaluru, India (Hybrid)", "greenhouse", age_days=0, prefs={}
    )
    assert fresh_score >= 80
    assert fresh_label == "HOT"
    assert lane == "AUTO_FORM"
    assert mode == "Hybrid"
    assert "Fresh ≤24h" in reasons

    stale_score, _, _, _, stale_reasons = score_job(
        company, "Senior Backend Software Engineer", "Bengaluru, India", "greenhouse", age_days=45, prefs={}
    )
    assert stale_score < fresh_score
    assert "Stale 30d+" in stale_reasons

    # US-only filtered out by default
    us_score, *_ = score_job(
        company,
        "Senior Backend Software Engineer",
        "San Francisco, California, USA",
        "greenhouse",
        age_days=0,
        prefs={},
    )
    assert us_score == -1


@pytest.mark.parametrize(("flags", "mode", "count"), [
    ({}, "live_index", 0),
    ({"JOBOS_DEMO": "1"}, "demo", 14),
    ({"JOBOS_DEMO": "1", "JOBOS_LIVE_INDEX": "1"}, "live_index", 0),
])
def test_serverless_entrypoint_requires_explicit_demo_and_never_crawls(tmp_path, flags, mode, count):
    import json
    import os
    import subprocess
    import sys

    env = {key: value for key, value in os.environ.items() if not key.startswith("JOBOS_")}
    env.update(flags)
    env["JOBOS_DB_PATH"] = str(tmp_path / "hosted.db")
    env["JOBOS_DEMO_SESSIONS_DIR"] = str(tmp_path / "sessions")
    script = """
import json, os
from unittest.mock import patch
from fastapi.testclient import TestClient
from api.index import app
with patch('jobos.server.live_index_background_loop', side_effect=AssertionError('Serverless crawl started')), \
     patch('jobos.server._daily_scheduler_loop', side_effect=AssertionError('Serverless crawl started')):
    with TestClient(app) as client:
        print(json.dumps(client.get('/api/stats/live').json()))
assert os.environ['JOBOS_DISABLE_SCHEDULER'] == '1'
"""
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True)
    stats = json.loads(result.stdout)
    assert stats["mode"] == mode
    assert stats["active_jobs"] == count
    assert stats["scan_running"] is False


def test_vercel_routes_every_path_to_fixed_persistent_live_origin():
    import json

    config = json.loads((Path(__file__).resolve().parents[1] / "vercel.json").read_text(encoding="utf-8"))
    assert config["framework"] is None and "functions" not in config
    assert "api/" in (Path(__file__).resolve().parents[1] / ".vercelignore").read_text().splitlines()
    assert config["rewrites"] == [{
        "source": "/",
        "destination": "https://ghostless.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/",
    }, {
        "source": "/:path*",
        "destination": "https://ghostless.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/:path*",
    }]


def test_vercel_only_canonicalizes_trailing_slashes_on_public_pages(live_env):
    import re
    from urllib.parse import urlsplit

    config = json.loads((Path(__file__).resolve().parents[1] / "vercel.json").read_text(encoding="utf-8"))
    assert "trailingSlash" not in config

    def redirect(path):
        # The edge rules use one constrained named segment; the query is not part of the path match.
        for rule in config["redirects"]:
            pattern = re.sub(r":(\w+)\(([^()]+)\)", r"(?P<\1>\2)", rule["source"])
            if match := re.fullmatch(pattern, path):
                assert rule["permanent"] and "?" not in rule["destination"]
                return re.sub(r":(\w+)", lambda m: match[m[1]], rule["destination"])
        return None

    pages = ["/companies", "/jobs", "/companies/stripe", "/companies/palo-alto-networks", "/jobs/india",
             "/jobs/europe", "/jobs/us", "/jobs/remote", "/internships", "/report", "/ghost-index",
             "/check", "/pricing", "/privacy", "/terms"]
    with TestClient(app, follow_redirects=False) as client:
        for path in pages:
            query = "source=site%20nav&filter=a%26b&filter=two"
            origin = client.get(path + "/?" + query)
            assert origin.status_code == 307
            canonical = urlsplit(origin.headers["location"])
            assert redirect(path + "/") == canonical.path == path and canonical.query == query
            assert redirect(path) is None
            assert client.get(path + "?" + query).status_code == 200
        assert client.get(redirect("/companies/unknown-fixture/")).status_code == 404
    for path in ("/", "/api/jobs/", "/auth/login/", "/static/js/bootstrap.js/", "/alerts/confirm/example/",
                 "/companies/stripe/card.png/", "/companies/stripe/badge.svg/", "/jobs/unknown/", "/missing/"):
        assert redirect(path) is None


def test_score_job_custom_profile_preferences() -> None:
    company = {"tier": "Tier 1", "conns": 0, "recs": 0}
    pm_prefs = {
        "include_keywords": ["product manager", "group pm"],
        "exclude_keywords": ["intern", "vp"],
        "strong_skills": ["ai", "payments"],
        "allow_us_only": True,
    }
    score, label, _, _, reasons = score_job(
        company, "Senior AI Product Manager", "San Francisco, USA", "ashby", age_days=1, prefs=pm_prefs
    )
    assert score >= 75
    assert label == "HOT"
    assert "Core Role Match" in reasons and "US" in reasons


def test_demo_api_filters_status_csv_and_security_headers(demo_client: TestClient) -> None:
    r_health = demo_client.get("/healthz")
    assert r_health.status_code == 200
    assert r_health.json()["ok"] is True
    assert r_health.json()["companies"] == 10
    assert r_health.headers["x-content-type-options"] == "nosniff"
    assert r_health.headers["x-frame-options"] == "DENY"

    r_stats = demo_client.get("/api/stats")
    assert r_stats.status_code == 200
    assert r_stats.json()["total_companies"] == 10

    # Ghost filter removes the 48-day-old evergreen listing
    r_all = demo_client.get("/api/jobs?page_size=50")
    r_no_ghost = demo_client.get("/api/jobs?freshness=no_ghost&page_size=50")
    assert r_no_ghost.json()["total"] == r_all.json()["total"] - 1

    # One-per-company deduplicates multi-role companies
    r_one = demo_client.get("/api/jobs?one_per_company=true&page_size=50")
    companies = [j["company_name"] for j in r_one.json()["items"]]
    assert len(companies) == len(set(companies))

    # Status update persists in isolated DB
    first_hash = r_all.json()["items"][0]["job_hash"]
    r_patch = demo_client.patch(f"/api/jobs/{first_hash}/status", json={"status": "SAVED"})
    assert r_patch.status_code == 200 and r_patch.json()["status"] == "SAVED"
    assert demo_client.get("/api/stats").json()["saved_jobs"] == 1

    # CSV export
    r_csv = demo_client.get("/api/export/csv?min_score=0&limit=5")
    assert r_csv.status_code == 200
    assert r_csv.headers["content-type"].startswith("text/csv")
    assert r_csv.text.splitlines()[0].startswith("company,tier,title,")

    # Preferences read endpoint
    r_prefs = demo_client.get("/api/preferences")
    assert r_prefs.status_code == 200
    assert "include_keywords" in r_prefs.json()


def test_doctor_runs_cleanly_against_isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "doc.db"))
    seed_demo_db()
    report = run_doctor()
    assert report["ok"] is True
    by_name = {c["name"]: c["status"] for c in report["checks"]}
    assert by_name["python"] == "OK"
    assert by_name["database"] == "OK"


@pytest.mark.parametrize("query,alternative", [
    ("Software Engineer, Backend", "SWE Backend"),
    ("Bengaluru, India", "Bangalore India"),
    ("Gurugram, India", "Gurgaon India"),
    ("Software Engineer: Payments", "SWE Payments"),
    ("Machine Learning, Research", "ML Research"),
    ("Site Reliability, Platform", "SRE Platform"),
    ("[Intern]; (SWE)", "Software Engineer Internship"),
])
def test_punctuated_search_matches_original_and_alias(query, alternative):
    terms = search_terms(query)
    assert terms and all(search_match(term, query) and search_match(term, alternative) for term in terms)


def test_punctuated_search_preserves_technical_tokens_and_intern_boundary():
    assert search_terms("(C++), [C#]; .NET: Node.js") == ["c++", "c#", ".net", "node.js"]
    [term] = search_terms("(intern)")
    assert not search_match(term, "Internal Systems Engineer")


@pytest.mark.parametrize("title,student", [
    ("Software Engineering Internship Program (Summer 2026)", True),
    ("Summer 2026 Software Engineer Intern Program", True),
    ("Software Developer Internship Programme", True),
    ("Intern Program Manager", False),
    ("Internship Program Coordinator", False),
    ("Software Engineering Internship Program Director", False),
])
def test_student_programs_exclude_administrators_not_participants(title, student):
    assert bool(STUDENT_ROLE.search(title)) is student
    assert search_match("intern", title) is student
    assert is_tech_student(title) is student


@pytest.mark.parametrize("title", [
    "Software Engineer Intern - Finance Systems",
    "Software Engineer Intern - Payroll Engineering",
    "Backend Software Engineer Intern (Sales Tools)",
    "Software Engineer Intern - Recruiting Infrastructure",
    "Software Engineer - New Grad (Finance Engineering)",
    "Full-stack Developer Intern - HR Tools",
    "Data Engineer Intern - Sales Analytics",
])
def test_software_student_roles_on_business_teams(title):
    assert is_tech_student(title)
    assert tech_priority(title) == tech_priority("Software Engineer")


@pytest.mark.parametrize("title", [
    "Software Sales Intern", "HR Systems Engineer", "Finance and Sales Engineer", "Talent Acquisition Intern",
])
def test_business_roles_are_not_software_jobs(title):
    assert not is_tech_student(title)
    assert tech_priority(title) < tech_priority("Software Engineer")


def test_role_and_city_search_matches_across_fields_and_rss(demo_client: TestClient) -> None:
    import xml.etree.ElementTree as ET

    response = demo_client.get("/api/jobs", params={"q": " engineer   HYDERABAD ", "loc": "india", "freshness": "no_ghost"})
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert all("engineer" in job["title"].lower() and "hyderabad" in job["location"].lower() for job in data["items"])
    assert demo_client.get("/api/jobs", params={"q": "engineer Atlantis"}).json()["total"] == 0
    assert demo_client.get("/api/jobs", params={"q": "%"}).json()["total"] == 0
    feed = demo_client.get("/api/feed.xml", params={"q": "engineer Hyderabad", "loc": "india", "freshness": "no_ghost"})
    assert len(ET.fromstring(feed.text).findall("./channel/item")) == 2
    assert demo_client.get("/ghost-index").status_code == 200


@pytest.mark.parametrize("query", ["engineer Hyderabad", "engineer Bangalore", "engineer Bengaluru", "%", "engineer Atlantis"])
def test_csv_export_honors_same_search_location_company_and_freshness_as_jobs(demo_client, query):
    import csv
    import io

    filters = {"q": query, "loc": "india", "company": "Databricks", "freshness": "no_ghost", "min_score": 0}
    jobs = demo_client.get("/api/jobs", params=filters).json()["items"]
    response = demo_client.get("/api/export/csv", params=filters)
    assert response.status_code == 200
    exported = list(csv.DictReader(io.StringIO(response.text)))
    assert {row["url"] for row in exported} == {job["url"] for job in jobs}


@pytest.mark.parametrize("sort", ["freshest", "newest", "score", "company"])
def test_grouped_csv_export_matches_opening_selection_and_discloses_cap(demo_client, sort):
    import csv
    import io

    filters = {"freshness": "no_ghost", "one_per_company": True, "sort": sort, "min_score": 0}
    jobs = demo_client.get("/api/jobs", params=filters).json()
    response = demo_client.get("/api/export/csv", params={**filters, "limit": 3})
    rows = list(csv.DictReader(io.StringIO(response.text)))
    assert [row["url"] for row in rows] == [job["url"] for job in jobs["items"][:3]]
    assert len({row["company"] for row in rows}) == 3
    assert response.headers["x-export-total"] == str(jobs["total"])
    assert response.headers["x-export-limit"] == "3"
    assert response.headers["x-export-truncated"] == "true"
    assert list(rows[0])[-1] == "url"


def test_explicit_company_always_returns_all_matches_in_openings_and_export(demo_client):
    import csv
    import io

    filters = {"company": "Stripe", "one_per_company": True, "min_score": 0}
    jobs = demo_client.get("/api/jobs", params=filters).json()
    exported = demo_client.get("/api/export/csv", params=filters)
    rows = list(csv.DictReader(io.StringIO(exported.text)))
    assert jobs["total"] == len(rows) == 2
    assert {row["url"] for row in rows} == {job["url"] for job in jobs["items"]}


def test_rss_uses_configured_origin_and_keeps_all_dates_in_self_link(demo_client, monkeypatch):
    import xml.etree.ElementTree as ET
    from urllib.parse import parse_qs, urlsplit

    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("SAAS_PUBLIC_ORIGIN", "https://testserver")
    response = demo_client.get("/api/feed.xml?freshness=&q=engineer", headers={"X-Forwarded-Proto": "https"})
    root = ET.fromstring(response.text)
    assert root.findtext("./channel/link") == "https://testserver/"
    self_url = root.find("./channel/{http://www.w3.org/2005/Atom}link").attrib["href"]
    assert self_url.startswith("https://testserver/")
    assert parse_qs(urlsplit(self_url).query, keep_blank_values=True)["freshness"] == [""]
    assert len(ET.fromstring(demo_client.get(self_url).text).findall("./channel/item")) == len(root.findall("./channel/item"))
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://jobs.example.test/")
    proxied = ET.fromstring(demo_client.get(
        "/api/feed.xml", headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "ghostless-six.vercel.app"},
    ).text)
    assert proxied.findtext("./channel/link") == "https://jobs.example.test/"
    untrusted = ET.fromstring(demo_client.get(
        "/api/feed.xml", headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "untrusted.example"},
    ).text)
    assert untrusted.findtext("./channel/link") == "https://jobs.example.test/"


@pytest.mark.parametrize("failure", ["timeout", "server_error", "rate_limit", "exhausted", "bad_json"])
def test_lever_board_retries_transient_failures_without_fabrication(failure, caplog):
    import asyncio
    import httpx
    from jobos.live_index import _fetch_single_board

    calls = []
    board = {"name": "Paytm", "ats_type": "lever", "url": "https://api.lever.co/v0/postings/paytm?mode=json"}
    listing = {
        "text": "Synthetic Backend Engineer", "categories": {"location": "Noida, India"},
        "createdAt": 1796910160012, "hostedUrl": "https://jobs.lever.co/paytm/synthetic-fixture",
        "descriptionPlain": "Synthetic Python platform fixture",
    }

    def handler(request):
        calls.append(request)
        if failure == "exhausted" or (failure == "timeout" and len(calls) == 1):
            raise httpx.ReadTimeout("Source timed out", request=request)
        if failure == "bad_json":
            return httpx.Response(200, text="not JSON")
        if len(calls) == 1 and failure in ("server_error", "rate_limit"):
            return httpx.Response(503 if failure == "server_error" else 429)
        return httpx.Response(200, json=[listing])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await _fetch_single_board(client, asyncio.Semaphore(1), board)

    _, jobs, ok = asyncio.run(run())
    expected = [10, 30, 30] if failure == "exhausted" else [10, 30]
    assert [call.extensions["timeout"]["read"] for call in calls] == expected
    if failure in ("exhausted", "bad_json"):
        assert not ok and jobs == []
        assert "Paytm failed" in caplog.text
    else:
        assert ok
        assert len(jobs) == 1 and jobs[0]["url"] == listing["hostedUrl"]


@pytest.mark.parametrize("size_header", [True, False])
def test_live_board_response_cap_stops_stream_without_parsing(monkeypatch, size_header):
    import asyncio

    import httpx

    from jobos import live_index

    reads = []
    board = {"name": "Fixture", "ats_type": "lever", "url": "https://api.lever.co/v0/postings/fixture"}

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(3):
                reads.append(i)
                yield b" " * 65536

    def handler(request):
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, headers={"Content-Length": "196608"} if size_header else {}, stream=Stream())

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await live_index._fetch_single_board(client, asyncio.Semaphore(1), board)

    assert live_index.MAX_BOARD_BYTES == 15 * 1024 * 1024
    monkeypatch.setattr(live_index, "MAX_BOARD_BYTES", 65536)
    assert asyncio.run(run()) == (board, [], False)
    assert reads == ([] if size_header else [0, 1])


@pytest.mark.parametrize("mode", ["live", "local", "both"])
def test_legacy_synthetic_rows_are_excluded_everywhere_without_deleting_data(tmp_path, monkeypatch, mode):
    import csv
    import io
    import xml.etree.ElementTree as ET
    from jobos.db import get_conn
    from jobos.mcp_server import tool_check_company_jobs, tool_get_ghost_index, tool_search_fresh_jobs

    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "mixed.db"))
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1" if mode in ("live", "both") else "0")
    monkeypatch.setenv("JOBOS_DEMO", "1" if mode == "both" else "0")
    seed_demo_db()
    conn = get_conn()
    real_urls = {
        "Stripe": "https://boards.greenhouse.io/stripe/jobs/real-101",
        "Databricks": "https://boards.greenhouse.io/databricks/jobs/real-102?note=ghostless_seed=not-a-marker",
    }
    for company, url in real_urls.items():
        conn.execute("UPDATE jobs SET url = ? WHERE company_name = ? AND LOWER(location) LIKE '%hyderabad%'", (url, company))
    conn.execute(
        "UPDATE jobs SET url = 'https://stripe.com/jobs?ghostless_seed=1' "
        "WHERE company_name = 'Stripe' AND LOWER(location) LIKE '%bengaluru%'"
    )
    conn.execute(
        "UPDATE jobs SET url = 'https://boards.greenhouse.io/databricks/jobs/old?view=all&ghostless_seed=2' "
        "WHERE company_name = 'Databricks' AND LOWER(location) LIKE '%bengaluru%'"
    )
    conn.execute("UPDATE jobs SET status = 'SAVED' WHERE company_name = 'Confluent'")
    sample_hash = conn.execute("SELECT job_hash FROM jobs WHERE company_name = 'Confluent'").fetchone()[0]
    conn.execute(
        "INSERT INTO applications (job_hash, company_name, title, url, applied_at, lane, resume_path, status, notes) "
        "SELECT job_hash, company_name, title, url, first_seen_at, apply_lane, '', 'APPLIED', 'Keep this note' "
        "FROM jobs WHERE job_hash = ?", (sample_hash,),
    )
    conn.execute(
        "INSERT INTO runs (run_type, started_at, finished_at, total_jobs, new_jobs, hot_jobs) "
        "VALUES ('live_index', '2026-01-01', '2026-01-01', 999, 999, 999)"
    )
    conn.commit()
    before = [dict(row) for row in conn.execute("SELECT * FROM jobs ORDER BY job_hash")]
    conn.close()
    with TestClient(app) as client:
        for path in ("/api/jobs?freshness=", "/api/jobs?status=ALL", "/api/jobs?one_per_company=true"):
            result = client.get(path).json()
            assert result["total"] == 2
            assert {job["url"] for job in result["items"]} == set(real_urls.values())
        feed = ET.fromstring(client.get("/api/feed.xml?freshness=").text)
        assert {item.findtext("link") for item in feed.findall("./channel/item")} == set(real_urls.values())
        exported = list(csv.DictReader(io.StringIO(client.get("/api/export/csv?status=ALL&min_score=0").text)))
        assert {row["url"] for row in exported} == set(real_urls.values())
        for path in ("/healthz", "/api/stats/live"):
            stats = client.get(path).json()
            assert stats["active_jobs"] == 2
            assert stats["companies_indexed"] == 2
            assert stats["example_jobs"] == 0
            assert stats["index_state"] == "ready"
        stats = client.get("/api/stats").json()
        assert stats["total_jobs"] == stats["to_apply_jobs"] == 2
        assert stats["saved_jobs"] == stats["applied_jobs"] == 0
        assert stats["ghost_jobs"] == stats["reposted_jobs"] == 0
        assert sum(tier["open_jobs"] for tier in stats["tier_breakdown"]) == 2
        assert "total_jobs" not in stats["last_run"]
        companies = client.get("/api/companies?has_jobs=true").json()
        assert {c["name"]: c["jobs_found"] for c in companies["items"]} == {"Stripe": 1, "Databricks": 1}
        assert client.get("/api/companies?q=Confluent").json()["items"][0]["jobs_found"] == 0
        assert client.get("/api/ghost-index").json()["total_open_roles"] == 2
        assert client.post(f"/api/apply/{sample_hash}", json={"live": False}).status_code == 404
        assert {j["url"] for j in tool_search_fresh_jobs({"freshness": "all"})["jobs"]} == set(real_urls.values())
        assert tool_get_ghost_index({})["total_open_roles"] == 2
        assert tool_check_company_jobs({"company_name": "Stripe"})["total_returned"] == 1
        assert tool_check_company_jobs({"company_name": "Confluent"})["total_returned"] == 0
    conn = get_conn()
    assert [dict(row) for row in conn.execute("SELECT * FROM jobs ORDER BY job_hash")] == before
    assert conn.execute("SELECT notes FROM applications WHERE job_hash = ?", (sample_hash,)).fetchone()[0] == "Keep this note"
    conn.close()


def test_synthetic_only_live_index_is_empty_and_initialization_is_non_destructive(tmp_path, monkeypatch):
    import xml.etree.ElementTree as ET
    from jobos.db import get_conn
    from jobos.live_index import LIVE_INDEX_STATE, initialize_public_index
    from jobos.mcp_server import tool_search_fresh_jobs

    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "empty-live.db"))
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DEMO", "0")
    monkeypatch.setitem(LIVE_INDEX_STATE, "running", False)
    seed_demo_db()
    initialize_public_index()
    initialize_public_index()
    with TestClient(app) as client:
        result = client.get("/api/jobs").json()
        assert result["items"] == [] and result["total"] == 0
        assert result["index_state"] == "unavailable"
        assert client.get("/healthz").json()["active_jobs"] == 0
        assert client.get("/api/stats").json()["total_jobs"] == 0
        assert client.get("/api/companies?has_jobs=true").json()["total"] == 0
        assert client.get("/api/ghost-index").json()["items"] == []
        assert ET.fromstring(client.get("/api/feed.xml").text).findall("./channel/item") == []
        assert len(client.get("/api/export/csv?status=ALL&min_score=0").text.splitlines()) == 1
        assert tool_search_fresh_jobs({"freshness": "all"})["total_matches"] == 0
        monkeypatch.setitem(LIVE_INDEX_STATE, "running", True)
        assert client.get("/api/jobs").json()["index_state"] == "indexing"
    conn = get_conn()
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 14
    conn.close()


def test_explicit_demo_keeps_synthetic_search_feed_and_counts(demo_client):
    import xml.etree.ElementTree as ET

    jobs = demo_client.get("/api/jobs?freshness=").json()
    assert jobs["mode"] == "demo" and jobs["total"] == 14
    assert all(job["url"].startswith("https://example.com/demo-jobs/") for job in jobs["items"])
    assert demo_client.get("/api/stats/live").json()["example_jobs"] == 14
    assert demo_client.get("/api/stats").json()["total_jobs"] == 14
    assert demo_client.get("/api/ghost-index").json()["total_open_roles"] == 14
    assert len(ET.fromstring(demo_client.get("/api/feed.xml?freshness=").text).findall("./channel/item")) == 14


def test_bangalore_and_bengaluru_are_equivalent_in_role_city_search_and_rss(demo_client):
    import xml.etree.ElementTree as ET

    def search(city, **filters):
        response = demo_client.get("/api/jobs", params={"q": f"engineer {city}", **filters})
        assert response.status_code == 200
        return {job["job_hash"] for job in response.json()["items"]}

    for filters in ({}, {"one_per_company": "true"}, {"freshness": "no_ghost", "loc": "india"}):
        assert search("Bangalore", **filters) == search("Bengaluru", **filters) != set()
    feeds = [
        ET.fromstring(demo_client.get("/api/feed.xml", params={"q": f"engineer {city}"}).text)
        for city in ("Bangalore", "Bengaluru")
    ]
    assert {node.text for node in feeds[0].findall("./channel/item/link")} == {
        node.text for node in feeds[1].findall("./channel/item/link")
    }


@pytest.mark.parametrize("status,payload,closed", [
    (503, {"error": "Temporarily unavailable"}, False),
    (200, {"error": "Temporarily unavailable"}, False),
    (200, "not json", False),
    (200, {"jobs": [{"title": "Incomplete listing"}]}, False),
    (200, {"jobs": []}, True),
])
def test_live_refresh_does_not_close_jobs_on_failed_or_invalid_sources(tmp_path, monkeypatch, status, payload, closed):
    import asyncio
    import json
    import httpx
    from jobos.db import get_conn
    from jobos.live_index import _persist_batch_results, initialize_public_index, refresh_live_index

    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "source-check.db"))
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DEMO", "0")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    board = {
        "name": "Stripe", "ats_type": "greenhouse", "slug": "stripe",
        "url": "https://boards-api.greenhouse.io/v1/boards/stripe/jobs",
    }
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"boards": [board]}), encoding="utf-8")
    initialize_public_index([board])
    _persist_batch_results([(board, [{
        "title": "Backend Engineer", "location": "Bengaluru, India",
        "url": "https://stripe.com/careers/listing/backend-engineer/source-test",
        "first_published_at": "2026-01-01T00:00:00Z",
    }], True)])
    conn = get_conn()
    conn.execute("UPDATE jobs SET last_seen_at = '2026-01-02T00:00:00Z'")
    conn.commit()
    conn.close()

    def handler(request):
        if isinstance(payload, str):
            return httpx.Response(status, text=payload)
        return httpx.Response(status, json=payload)

    async def refresh():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await refresh_live_index(catalog_path=catalog, client=client)

    result = asyncio.run(refresh())
    assert result["boards_ok"] == int(closed)
    assert result["boards_err"] == int(not closed)
    with TestClient(app) as client:
        jobs = client.get("/api/jobs", params={"status": "ALL"}).json()["items"]
        assert len(jobs) == 1
        assert jobs[0]["status"] == ("CLOSED" if closed else "NEW")
        assert jobs[0]["last_seen_at"] == "2026-01-02T00:00:00Z"
        assert jobs[0]["first_published_at"] == "2026-01-01T00:00:00Z"
        assert jobs[0]["source_health_ok"] == int(closed)
        assert jobs[0]["source_last_checked_at"] > jobs[0]["last_seen_at"]


def test_webhook_alerts_ssrf_guard_and_formatting() -> None:
    import json
    from jobos.alerts import send_hot_jobs_alert, validate_webhook_url

    with pytest.raises(ValueError, match="https://"):
        validate_webhook_url("http://hooks.slack.com/services/T/B/K")
    with pytest.raises(ValueError, match="loopback"):
        validate_webhook_url("https://127.0.0.1/hook")
    with pytest.raises(ValueError, match="loopback"):
        validate_webhook_url("https://169.254.169.254/latest/meta-data/")

    sent_payloads: list[dict] = []

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

    def _opener(req, timeout=4.0):
        sent_payloads.append(json.loads(req.data.decode("utf-8")))
        return _Resp()

    res = send_hot_jobs_alert(
        [
            {
                "company_name": "Stripe",
                "title": "Backend SWE",
                "location": "Bengaluru",
                "fit_score": 92,
                "url": "https://stripe.com/jobs/1",
            }
        ],
        webhook_url="https://discord.com/api/webhooks/1/abc",
        opener=_opener,
    )
    assert res is not None and res.sent is True
    assert "Ghostless" in sent_payloads[0]["content"] and "Stripe" in sent_payloads[0]["content"]


def test_public_demo_session_isolation_autofill_and_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOS_DEMO", "1")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "base.db"))
    monkeypatch.setenv("JOBOS_DEMO_SESSIONS_DIR", str(tmp_path / "sessions"))

    with TestClient(app) as visitor_a, TestClient(app) as visitor_b:
        jobs_a = visitor_a.get("/api/jobs?page_size=50").json()
        jobs_b = visitor_b.get("/api/jobs?page_size=50").json()
        assert jobs_a["total"] == 14
        assert jobs_b["total"] == 14

        first_hash = jobs_a["items"][0]["job_hash"]
        assert visitor_a.patch(f"/api/jobs/{first_hash}/status", json={"status": "SKIPPED"}).status_code == 200
        assert visitor_a.get("/api/jobs?page_size=50").json()["total"] == 13
        assert visitor_b.get("/api/jobs?page_size=50").json()["total"] == 14

        r_apply = visitor_a.post(f"/api/apply/{first_hash}", json={"live": False})
        assert r_apply.status_code == 200
        assert r_apply.json()["status"] == "DEMO_DRY_RUN"

        r_scan = visitor_a.post("/api/scan")
        assert r_scan.status_code == 200
        assert r_scan.json()["started"] is False
        assert r_scan.json()["demo"] is True

        assert visitor_a.put("/api/preferences", json={"include_keywords": ["rust"]}).status_code == 200
        assert visitor_a.get("/api/preferences").json()["include_keywords"] == ["rust"]
        assert visitor_b.get("/api/preferences").json()["include_keywords"] == []

        r_add = visitor_a.post("/api/companies", json={"name": "Acme Demo", "career_url": "http://127.0.0.1:1/nope"})
        assert r_add.status_code == 422
        r_add = visitor_a.post("/api/companies", json={"name": "Acme Demo", "career_url": "https://careers.example.test/"})
        assert r_add.status_code == 200 and r_add.json()["ok"] is True
        assert visitor_a.get("/api/stats").json()["total_companies"] == 11
        assert visitor_b.get("/api/stats").json()["total_companies"] == 10


def test_ghost_xray_tiers_hidden_repost_and_repost_increment() -> None:
    from datetime import datetime, timedelta, UTC
    from jobos.ghost_xray import compute_ghost_xray

    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)

    # FRESH: <=3d, 0 reposts
    fresh = compute_ghost_xray(
        (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now=now,
    )
    assert fresh["freshness_tier"] == "FRESH"
    assert fresh["days_open"] == 2
    assert fresh["repost_count"] == 0

    # ACTIVE: 4..21d
    active = compute_ghost_xray(
        (now - timedelta(days=12)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now - timedelta(days=12)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now=now,
    )
    assert active["freshness_tier"] == "ACTIVE"
    assert active["days_open"] == 12

    # AGING: 22..45d without hidden repost
    aging = compute_ghost_xray(
        (now - timedelta(days=33)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now=now,
    )
    assert aging["freshness_tier"] == "AGING"
    assert aging["days_open"] == 33

    # GHOST by age (>45d)
    old_ghost = compute_ghost_xray(
        (now - timedelta(days=52)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now - timedelta(days=52)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now=now,
    )
    assert old_ghost["freshness_tier"] == "GHOST"
    assert "52d" in old_ghost["ghost_reason"]

    # GHOST by hidden repost (updated_at - first_published_at >= 21d even if <45d total)
    hidden_repost = compute_ghost_xray(
        (now - timedelta(days=28)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        prev_updated_at=(now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        prev_repost_count=0,
        now=now,
    )
    assert hidden_repost["freshness_tier"] == "GHOST"
    assert hidden_repost["is_hidden_repost"] is True
    assert hidden_repost["repost_count"] == 1
    assert "Updated +27d after publish" in hidden_repost["ghost_reason"]


def test_ats_ssrf_allowlist_and_public_catalog() -> None:
    from jobos.ghost_xray import validate_ats_url
    from jobos.live_index import load_public_catalog

    # Allowed official ATS JSON hosts
    assert validate_ats_url("https://boards-api.greenhouse.io/v1/boards/stripe/jobs?content=false").startswith(
        "https://"
    )
    assert validate_ats_url("https://api.ashbyhq.com/posting-api/job-board/openai").startswith("https://")
    assert validate_ats_url("https://api.lever.co/v0/postings/cred?mode=json").startswith("https://")
    assert validate_ats_url("https://api.smartrecruiters.com/v1/companies/Wise/postings").startswith("https://")

    # Blocked SSRF vectors
    for bad in [
        "http://boards-api.greenhouse.io/v1/boards/stripe/jobs",
        "https://127.0.0.1/v1/boards/stripe/jobs",
        "https://169.254.169.254/latest/meta-data/",
        "https://evil.example.com/v1/boards/stripe/jobs",
        "https://user:pass@boards-api.greenhouse.io/v1/boards/stripe/jobs",
        "https://boards-api.greenhouse.io.evil.com/jobs",
    ]:
        with pytest.raises(ValueError):
            validate_ats_url(bad)

    catalog = load_public_catalog()
    assert len(catalog) >= 120
    for board in catalog:
        if board.get("link_only"):
            assert "url" not in board and board["career_url"].startswith("https://")
        else:
            validate_ats_url(board["url"])


def test_live_index_isolation_ghost_index_rss_events_and_ui(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import json
    import xml.etree.ElementTree as ET
    from datetime import datetime, timedelta, UTC
    import httpx
    from jobos.live_index import refresh_live_index
    from jobos.db import get_conn

    db_file = tmp_path / "live_public.db"
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://jobs.example.test")
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_DB_PATH", str(db_file))
    monkeypatch.delenv("JOBOS_DEMO", raising=False)

    # Create a tiny deterministic catalog pointing to allowlisted ATS hosts (mocked in-memory)
    cat_path = tmp_path / "mini_catalog.json"
    cat_path.write_text(
        json.dumps(
            {
                "boards": [
                    {
                        "name": "Stripe",
                        "ats_type": "greenhouse",
                        "slug": "stripe",
                        "url": "https://boards-api.greenhouse.io/v1/boards/stripe/jobs?content=false",
                        "tier": "Tier 1 - Global Fintech",
                        "domain": "Payments",
                        "comp_band": "$220k-$340k",
                        "market": "India / US",
                        "regions": "India,US",
                        "career_url": "https://stripe.com/jobs",
                    },
                    {
                        "name": "OpenAI",
                        "ats_type": "ashby",
                        "slug": "openai",
                        "url": "https://api.ashbyhq.com/posting-api/job-board/openai?includeCompensation=true",
                        "tier": "Tier 1 - Frontier AI",
                        "domain": "AI",
                        "comp_band": "$260k-$450k",
                        "market": "US / Europe",
                        "regions": "US,Europe",
                        "career_url": "https://openai.com/careers",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    now = datetime.now(UTC)
    fresh_iso = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_iso = (now - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mid_iso = (now - timedelta(days=25)).strftime("%Y-%m-%dT%H:%M:%SZ")

    gh_payload = {
        "jobs": [
            {
                "title": "Senior Backend Engineer, Payments",
                "location": {"name": "Bengaluru, India"},
                "absolute_url": "https://boards.greenhouse.io/stripe/jobs/101",
                "first_published": fresh_iso,
                "updated_at": fresh_iso,
                "departments": [{"name": "Payments"}],
            },
            {
                "title": "Distributed Systems Engineer (Evergreen)",
                "location": {"name": "San Francisco, CA"},
                "absolute_url": "https://boards.greenhouse.io/stripe/jobs/102",
                "first_published": old_iso,
                "updated_at": fresh_iso,
                "departments": [{"name": "Infra"}],
            },
        ]
    }
    ashby_payload = {
        "jobs": [
            {
                "title": "Software Engineer, Inference Runtime",
                "location": "London, UK",
                "isRemote": True,
                "jobUrl": "https://jobs.ashbyhq.com/openai/201",
                "publishedAt": fresh_iso,
                "updatedAt": fresh_iso,
                "department": "Inference",
                "descriptionPlain": "Build high-throughput Python and Rust LLM inference systems.",
            },
            {
                "title": "Platform Security Engineer",
                "location": "San Francisco, CA",
                "isRemote": False,
                "jobUrl": "https://jobs.ashbyhq.com/openai/202",
                "publishedAt": mid_iso,
                "updatedAt": fresh_iso,
                "department": "Security",
            },
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json=gh_payload)
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json=ashby_payload)
        return httpx.Response(404)

    async def _run_crawl() -> dict:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await refresh_live_index(concurrency=4, catalog_path=cat_path, client=client)

    with TestClient(app) as client:
        # A cold start registers the catalog but never fabricates job listings.
        r_health_boot = client.get("/healthz")
        assert r_health_boot.status_code == 200
        assert r_health_boot.json()["mode"] == "live_index"
        assert r_health_boot.json()["active_jobs"] == 0
        assert r_health_boot.json()["index_state"] == "unavailable"

        # A legacy seeded database also stays empty publicly, without losing its rows.
        seed_demo_db()
        assert client.get("/api/jobs").json()["total"] == 0

        # Run mocked live ATS refresh.
        crawl_res = asyncio.run(_run_crawl())
        assert crawl_res["boards_ok"] == 2
        assert crawl_res["jobs_indexed"] == 4
        conn = get_conn()
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 18
        conn.close()

        # Live stats reflect 2 FRESH, 2 GHOST (one >45d, one hidden repost 24d gap)
        live = client.get("/api/stats/live").json()
        assert live["live_jobs"] == 4
        assert live["fresh_72h_jobs"] == 2
        assert live["ghost_jobs"] == 2

        # Shared DB isolation: PATCH status in live_index is client_only and never mutates shared DB
        all_jobs = client.get("/api/jobs?freshness=&page_size=50").json()
        assert all_jobs["total"] == 4
        first_hash = all_jobs["items"][0]["job_hash"]
        r_patch = client.patch(f"/api/jobs/{first_hash}/status", json={"status": "SKIPPED"})
        assert r_patch.status_code == 200 and r_patch.json()["client_only"] is True
        assert client.get("/api/jobs?freshness=&page_size=50").json()["total"] == 4

        # Hide Ghosts removes the 2 ghost roles
        no_ghost = client.get("/api/jobs?freshness=no_ghost&page_size=50").json()
        assert no_ghost["total"] == 2
        assert all(j["freshness_tier"] != "GHOST" for j in no_ghost["items"])

        # Location filtering (India & Remote)
        assert client.get("/api/jobs?loc=india&freshness=no_ghost").json()["total"] == 1
        assert client.get("/api/jobs?loc=remote&freshness=no_ghost").json()["total"] == 1

        # /api/ghost-index leaderboard
        gi = client.get("/api/ghost-index?sort=ghost_pct").json()
        assert gi["total_companies"] == 2
        assert gi["total_open_roles"] == 4
        assert gi["overall_ghost_pct"] == 50.0
        assert gi["stale_over45_count"] == gi["refreshed_under45_count"] == 1
        assert gi["stale_over45_pct"] == gi["refreshed_under45_pct"] == 25.0
        for row in [gi, *gi["items"]]:
            assert row["stale_over45_count"] + row["refreshed_under45_count"] == row["ghost_count"]
        stripe = client.get("/api/ghost-index?q=Stripe").json()
        assert stripe["stale_over45_pct"] == 50.0 and stripe["refreshed_under45_count"] == 0
        assert stripe["items"][0]["stale_over45_count"] == 1  # Long open AND updated; count it only once.
        limited = client.get("/api/ghost-index?limit=1").json()
        assert len(limited["items"]) == 1 and limited["ghost_count"] == 2
        assert all("health_grade" in row and "median_days_open" in row for row in gi["items"])

        # /api/feed.xml valid RSS 2.0 XML honoring filters
        rss = client.get("/api/feed.xml?loc=india&freshness=no_ghost", headers={"User-Agent": "Mozilla/5.0"})
        assert rss.status_code == 200
        assert "application/rss+xml" in rss.headers["content-type"]
        root = ET.fromstring(rss.text)
        assert root.tag == "rss"
        items = root.findall("./channel/item")
        assert len(items) == 1
        assert "Stripe" in (items[0].findtext("title") or "")

        # Cookieless events: real browser UA counted, bot UA & /healthz ignored
        r_bot = client.post("/api/events", json={"event": "apply"}, headers={"User-Agent": "curl/8.5", "Origin": "https://jobs.example.test"})
        assert r_bot.status_code == 200 and r_bot.json()["counted"] is False
        r_human = client.post(
            "/api/events", json={"event": "apply"}, headers={"User-Agent": "Mozilla/5.0 Safari/537.36", "Origin": "https://jobs.example.test"}
        )
        assert r_human.status_code == 200 and r_human.json()["counted"] is True
        events = client.get("/api/stats/live").json()["events"]
        assert events["applies"] == 1
        assert events["rss_fetches"] == 1

        # UI & OpenGraph SVG smoke check
        ui = client.get("/")
        assert ui.status_code == 200
        assert "Match Resume" in ui.text
        assert "Ghost Index" in ui.text
        assert "og:image" in ui.text
        og = client.get("/og-image.svg")
        assert og.status_code == 200 and "<svg" in og.text


def test_mcp_server_protocol_and_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    from jobos.mcp_server import handle_jsonrpc_message

    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "mcp_test.db"))
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_DEMO", "1")
    monkeypatch.delenv("JOBOS_LIVE_INDEX", raising=False)
    seed_demo_db()

    init_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "ghostless-mcp"

    assert handle_jsonrpc_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    list_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tool_names = {t["name"] for t in list_resp["result"]["tools"]}
    assert tool_names == {
        "search_fresh_jobs", "get_ghost_index", "check_company_jobs", "list_supported_ats",
        "scout_match_jobs", "prepare_application_evidence",
    }

    # search_fresh_jobs
    r_search = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "search_fresh_jobs", "arguments": {"location": "india", "freshness": "hide_ghosts"}},
        }
    )
    assert r_search["result"]["isError"] is False
    search_data = json.loads(r_search["result"]["content"][0]["text"])
    assert search_data["returned"] >= 1
    assert all(j["freshness_tier"] != "GHOST" for j in search_data["jobs"])

    # get_ghost_index
    r_gi = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "get_ghost_index", "arguments": {"sort": "ghost_pct"}},
        }
    )
    gi_data = json.loads(r_gi["result"]["content"][0]["text"])
    assert gi_data["total_companies"] == 10
    assert gi_data["items"][0]["company_name"] == "Confluent"

    # check_company_jobs
    r_co = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "check_company_jobs", "arguments": {"company_name": "Stripe"}},
        }
    )
    co_data = json.loads(r_co["result"]["content"][0]["text"])
    assert co_data["company"]["name"] == "Stripe"
    assert co_data["total_returned"] == 2

    # list_supported_ats
    r_ats = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "list_supported_ats", "arguments": {}}}
    )
    ats_data = json.loads(r_ats["result"]["content"][0]["text"])
    assert ats_data["total_verified_public_boards"] >= 120
    assert "boards-api.greenhouse.io" in ats_data["allowed_ats_hosts"]

    # Unknown tool returns JSON-RPC error
    r_err = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "nonexistent_tool", "arguments": {}}}
    )
    assert "error" in r_err and r_err["error"]["code"] == -32602
