"""Synthetic board responses only. No assertion about a live employer's availability."""

import asyncio
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from jobos import live_index as live, scanner, seo, workday_cxs as wd
from jobos.crawl import CrawlPolicy, Provider
from jobos.db import get_conn
from jobos.saas import alerts
from jobos.server import app
from storage_fixtures import live_env as live_env

COURSERA = next(b for b in live.load_public_catalog() if b["name"] == "Coursera")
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
    board = WORKDAY if fault == "timeout" else COURSERA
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
    assert live._persist_batch_results([_fetch(monkeypatch, board, failed, unavailable)]) == (0, 1, 0, 0)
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
