"""Synthetic board responses only. No assertion about a live employer's availability."""

import asyncio
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from jobos import checker, history, live_index as live, scanner, seo, workday_cxs as wd
from jobos.crawl import CrawlPolicy, Provider
from jobos.db import get_conn
from jobos.saas import alerts
from jobos.server import app
from storage_fixtures import live_env as live_env

COURSERA = next(b for b in live.load_public_catalog() if b["name"] == "Coursera")
LEGACY = {**COURSERA, "link_only": False, "url": "https://boards-api.greenhouse.io/v1/boards/coursera/jobs?content=false"}
WORKDAY = dict(name="Window Fixture", slug="window", ats_type="workday",
               url="https://window.wd1.myworkdayjobs.com/wday/cxs/window/Site/jobs")
POST = dict(title="Software Engineer", externalPath="/job/Pune/Engineer_R1", locationsText="Pune")


def _fetch(monkeypatch, board, policy, handler):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
            async def post(ep, address, body):
                return await client.post(ep.url, json=body)

            monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
            monkeypatch.setattr(wd, "_post", post)
            return await live._fetch_single_board(client, asyncio.Semaphore(1), board, policy)

    return asyncio.run(run())


@pytest.mark.parametrize("fault", ["timeout", "missing", "cooldown", "error_envelope", "wrong_total"])
def test_unverified_board_preserves_observations_not_new_badges_or_alerts(live_env, monkeypatch, fault):
    board = WORKDAY if fault == "timeout" else LEGACY
    ats = board["ats_type"]
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    first = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setattr(live, "utc_now", lambda: now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    monkeypatch.setattr(alerts, "now", lambda: now)
    policy = CrawlPolicy(clock=lambda: 0, utc=lambda: now, sleep=AsyncMock())
    previous_careers = "https://about.coursera.org/careers"
    live.initialize_public_index([{**board, "career_url": previous_careers} if fault == "missing" else board])

    def healthy(request):
        if ats == "workday":
            return httpx.Response(200, json={"total": 1, "jobPostings": [{**POST, "postedOn": first[:10]}]})
        job = dict(id=1, title="Data Engineer", first_published=first, absolute_url="https://example.test/jobs/1")
        return httpx.Response(200, json={"jobs": [job], "meta": {"total": 1}})

    def unavailable(request):
        if fault == "timeout":
            raise httpx.ReadTimeout("fixture", request=request)
        if fault == "missing":
            return httpx.Response(404, json={"error": "Board not found"})
        if fault == "cooldown":
            pytest.fail("Skipped board made a request")
        failure = {"error": "Board not found"} if fault == "error_envelope" else {"meta": {"total": 3}}
        return httpx.Response(200, json={"jobs": [], **failure})

    assert live._persist_batch_results([_fetch(monkeypatch, board, policy, healthy)]) == (1, 0, 1, 1)
    [prior] = alerts._fresh_jobs()
    if fault == "missing":
        live.initialize_public_index([board])
    now += timedelta(minutes=1)
    failed = CrawlPolicy(clock=lambda: 0, utc=lambda: now, sleep=AsyncMock())
    if fault == "cooldown":
        failed.providers[ats] = Provider(until=60)
    assert live._persist_batch_results([_fetch(monkeypatch, board, failed, unavailable)]) == (0, int(fault != "cooldown"), 0, 0)
    metrics = failed.metrics()[ats]
    assert metrics["last_good_at"] is None
    assert metrics["parse_errors"] == (2 if fault in {"wrong_total", "error_envelope"} else 0)
    assert not alerts._fresh_jobs()
    with closing(get_conn()) as conn:
        [row] = conn.execute(f"""SELECT j.*, c.last_checked_at, c.health_ok, {live.RETAINED_SQL} AS retained
                                  FROM jobs j JOIN companies c ON j.company_name=c.name""").fetchall()
    assert row["status"] == "NEW" and row["retained"] and not row["health_ok"] and not row["is_new_this_run"]
    assert row["first_seen_at"] == row["last_seen_at"] == first
    assert row["last_checked_at"] == (first if fault == "cooldown" else live.utc_now())
    assert not live.query_ghost_index()["overall_fresh_pct"]
    if fault == "missing":
        seo.rebuild_seo_snapshot()
        response = TestClient(app).get("/companies/coursera")
        assert response.status_code == 200
        assert 'href="https://careers.coursera.com/jobs/search/careers"' in response.text
        assert f'href="{previous_careers}"' not in response.text
        assert "Search Coursera careers" in response.text
        assert "Latest source check failed. Availability unconfirmed." in response.text
        assert "Try original link" in response.text and "Direct Apply" not in response.text
    now += timedelta(minutes=1)
    assert live._persist_batch_results([_fetch(monkeypatch, board, policy, healthy)]) == (1, 0, 1, 0)
    [recovered] = alerts._fresh_jobs()
    assert recovered["job_hash"] == prior["job_hash"] and recovered["last_seen_at"] == live.utc_now()
    assert live.query_ghost_index()["overall_fresh_pct"] == 100


def test_careers_only_retains_old_evidence_without_ats_checks_or_alerts(live_env, monkeypatch, tmp_path):
    assert COURSERA.get("link_only") is True and "url" not in COURSERA
    catalog = tmp_path / "boards.json"
    catalog.write_text(json.dumps({"boards": [COURSERA]}))
    first = history._stamp(datetime.now(UTC) - timedelta(hours=1))
    job = dict(title="Data Engineer", external_job_id="1", url="https://boards.greenhouse.io/coursera/jobs/1",
               first_published_at=first)

    def forbidden(*args):
        pytest.fail("A link-only employer must not make a provider request")

    async def sweep():
        async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as http:
            return await live.refresh_live_index(client=http, catalog_path=catalog)

    monkeypatch.setattr(checker, "_fetch", forbidden)
    with TestClient(app) as client:
        directory = client.get("/companies").text
        assert "Careers link only" in directory and "Search Coursera careers" in directory
        assert f'href="{COURSERA["career_url"]}"' in directory
        live.ensure_catalog_companies([LEGACY])
        batch = [(LEGACY, [job], True)]
        live._persist_batch_results(batch, checked_at=first)
        history.sync_board_batch_to_history(history.get_history_db(), batch)
        assert len(alerts._fresh_jobs()) == 1
        for _ in range(2):
            result = asyncio.run(sweep())
            assert result["published"] and result["boards_link_only"] == result["boards_total"] == 1
            assert not result["boards_ok"] and not result["boards_err"] and not result["by_ats"]["greenhouse"]["attempted"]
        with closing(get_conn()) as conn:
            [row] = conn.execute("SELECT ats_configs_json,check_status,last_checked_at,fail_streak FROM companies WHERE name='Coursera'")
            assert tuple(row) == ("[]", "link_only", first, 0)
        assert not alerts._fresh_jobs() and not client.get("/api/companies?q=Coursera&ats=api").json()["total"]
        [role] = client.get("/api/jobs?company=Coursera").json()["items"]
        assert role["source_retained"] and role["source_check_status"] == "link_only" and role["last_seen_at"] == first
        assert not role["is_new_this_run"]
        assert not client.get("/api/jobs?company=Coursera&freshness=7d").json()["total"]
        assert client.get("/api/companies/coursera").json()["unconfirmed_recent_count"] == 1
        for path in ("/companies/coursera", "/check/greenhouse/coursera/1"):
            page = client.get(path)
            assert "Careers link only" in page.text and "Search Coursera careers" in page.text
            assert "Direct Apply" not in page.text and "Check failed" not in page.text
        assert "UNCONFIRMED" in client.get("/api/feed.xml?company=Coursera").text
        assert client.get("/healthz").json()["indexing"]["inventory"]["link_only_boards"] == 1
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "cold.db"))
    with TestClient(app) as client:
        [role] = client.get("/api/jobs?company=Coursera").json()["items"]
        assert role["last_seen_at"] == first and role["source_retained"] and not alerts._fresh_jobs()


def test_link_only_retains_inventory_without_counting_as_a_greenhouse_feed(live_env):
    failed = {**LEGACY, "name": "Down", "slug": "down"}
    healthy = {**LEGACY, "name": "Healthy", "slug": "healthy"}
    boards = [LEGACY, failed, healthy]
    live.ensure_catalog_companies(boards)
    stamp = history._stamp(datetime.now(UTC) - timedelta(hours=1))
    live._persist_batch_results([
        (board, [dict(title="Data Engineer", url=f"https://example.test/{board['slug']}", first_published_at=stamp)], True)
        for board in boards
    ], checked_at=stamp)
    live._persist_batch_results([(LEGACY, [], False), (failed, [], False)])
    live.ensure_catalog_companies([COURSERA])
    snap = seo.rebuild_seo_snapshot()

    with closing(TestClient(app)) as client:
        stats = client.get("/api/stats").json()
        assert stats["ats_breakdown"] == {"greenhouse": 2, "link_only": 1}
        assert stats["api_companies"] == client.get("/api/companies?ats=greenhouse").json()["total"] == 2
        [link] = client.get("/api/companies?ats=link_only").json()["items"]
        assert link["name"] == "Coursera" and link["career_url"] == COURSERA["career_url"]
        assert stats["companies_indexed"] == snap.report.active_companies == 3
        assert stats["retained_jobs"] == 2 and stats["fresh_72h_jobs"] == 1
        assert snap.companies["coursera"].grade_limit == "Careers link only"
        assert snap.companies["down"].grade_limit == "Check failed"
        page = client.get("/report").text
        assert "3 indexed listings across 3 employers. Fully checked ATS feeds: 1." in page
        assert "3 active feeds" not in page and "3 ATS feeds" not in page


def test_current_observation_is_required_for_search_and_email_but_their_date_windows_differ(live_env, monkeypatch):
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    monkeypatch.setattr(alerts, "now", lambda: now)
    board = {**LEGACY, "name": "Fixture", "slug": "fixture"}
    monkeypatch.setattr(live, "load_public_catalog", lambda: [board])
    roles = [dict(title=f"Software Engineer {hours}", url=f"https://example.test/jobs/{hours}",
                  first_published_at=history._stamp(now - timedelta(hours=hours))) for hours in (24, 84)]
    with TestClient(app) as client:
        live._persist_batch_results([(board, roles, True)], checked_at=history._stamp(now))
        seo.rebuild_seo_snapshot()
        scout_feed = "/api/scout/feed.xml?required=engineer&freshness=fresh_72h"
        assert client.get("/api/jobs?freshness=fresh_72h").json()["total"] == 2
        assert client.get(scout_feed).text.count("<item>") == 2
        assert [j["title"] for j in alerts._fresh_jobs()] == ["Software Engineer 24"]
        with closing(get_conn()) as conn, conn:
            conn.execute("UPDATE companies SET last_checked_at=?", (history._stamp(now + timedelta(minutes=1)),))
        assert not alerts._fresh_jobs()
        assert not client.get("/api/jobs?freshness=fresh_72h").json()["total"]
        assert "<item>" not in client.get(scout_feed).text
        assert not client.get("/api/ghost-index").json()["overall_fresh_pct"]
        assert all(j["source_retained"] for j in client.get("/api/jobs").json()["items"])


@pytest.mark.parametrize("status", [204, 206])
def test_non_ok_workday_status_cannot_publish_a_prefix(monkeypatch, status):
    policy = CrawlPolicy(sleep=AsyncMock())
    board = {**WORKDAY, "india_applied_facets": {"locationCountry": [wd.WORKDAY_INDIA_COUNTRY_ID]}}

    def respond(request):
        if json.loads(request.content)["appliedFacets"]:
            return httpx.Response(status)
        return httpx.Response(200, json={"total": 1, "jobPostings": [POST]})

    result, jobs, ok = _fetch(monkeypatch, board, policy, respond)
    assert not ok and not jobs and not result["truncated"]
    metrics = policy.metrics()["workday"]
    assert metrics["boards_err"] == 1 and metrics["retries"] == metrics["parse_errors"] == 0


@pytest.mark.parametrize("page, observed", [
    ({"total": 2, "jobPostings": [POST, POST]}, ["R1"]),
    ({"total": 1, "offset": 20, "jobPostings": [POST]}, []),
    ({"total": 1, "jobPostings": [{}]}, []),
])
def test_local_workday_raw_count_alone_cannot_authorize_closures(monkeypatch, page, observed):
    monkeypatch.setattr(scanner, "pinned_request", AsyncMock(return_value=httpx.Response(200, json=page)))
    policy = CrawlPolicy(sleep=AsyncMock())

    async def fetch():
        async with httpx.AsyncClient(trust_env=False) as client:
            return await scanner.fetch_feed(client, {}, asyncio.Semaphore(1), WORKDAY,
                                            {"type": "workday", "url": WORKDAY["url"]}, policy)

    _, _, jobs, complete = asyncio.run(fetch())
    assert not complete
    assert [j["external_job_id"] for j in jobs] == observed
    assert policy.metrics()[httpx.URL(WORKDAY["url"]).host]["boards_err"] == int(not observed)
