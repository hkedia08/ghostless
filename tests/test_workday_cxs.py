"""Comprehensive pytest suite for Ghostless Workday CXS crawler module."""

from __future__ import annotations

import asyncio
import json
import socket
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from jobos import history, live_index as live, scanner, seo, workday_cxs as wd
from jobos.crawl import CrawlPolicy, Oversized
from jobos.db import get_conn
from jobos.ghost_xray import compute_ghost_xray
from jobos.server import app
from storage_fixtures import empty_db as empty_db, live_env as live_env

REF_NOW = datetime.now(UTC).replace(microsecond=0)
BOARDS = [b for b in live.load_public_catalog() if b["ats_type"] == "workday"]
BOARD = BOARDS[0]


@pytest.mark.parametrize(
    ("url", "tenant", "wd_cluster", "site"),
    [
        (
            "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs",
            "nvidia",
            "wd5",
            "NVIDIAExternalCareerSite",
        ),
        ("https://citi.wd5.myworkdayjobs.com/wday/cxs/citi/2/jobs", "citi", "wd5", "2"),
        (
            "https://salesforce.wd12.myworkdayjobs.com/wday/cxs/salesforce/External_Career_Site/jobs",
            "salesforce",
            "wd12",
            "External_Career_Site",
        ),
        (
            "https://walmart.wd504.myworkdayjobs.com:443/wday/cxs/walmart/WalmartExternal/jobs",
            "walmart",
            "wd504",
            "WalmartExternal",
        ),
        ("https://expedia.wd108.myworkdayjobs.com/wday/cxs/expedia/search/jobs", "expedia", "wd108", "search"),
        (
            "https://my-corp.wd1.myworkdayjobs.com/wday/cxs/my-corp/External-Site_01/jobs",
            "my-corp",
            "wd1",
            "External-Site_01",
        ),
    ],
)
def test_validate_workday_cxs_url_valid(url: str, tenant: str, wd_cluster: str, site: str) -> None:
    ep = wd.parse_workday_cxs_url(url)
    assert ep.tenant == tenant
    assert ep.wd_cluster == wd_cluster
    assert ep.site == site
    assert ep.url == f"https://{tenant}.{wd_cluster}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
    assert wd.validate_workday_cxs_url(url) == ep.url


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "http://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs",
        "file:///etc/passwd",
        "ftp://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/Site/jobs",
        "https://boards-api.greenhouse.io/v1/boards/stripe/jobs",
        "https://nvidia.wd5.myworkdayjobs.com.evil.com/wday/cxs/nvidia/Site/jobs",
        "https://evil-myworkdayjobs.com/wday/cxs/evil/Site/jobs",
        "https://nvidia.myworkdayjobs.com/wday/cxs/nvidia/Site/jobs",  # missing wd{n}
        "https://127.0.0.1/wday/cxs/nvidia/Site/jobs",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5/wday/cxs/nvidia/Site/jobs",
        "https://[::1]/wday/cxs/nvidia/Site/jobs",
        "https://user:pass@nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/Site/jobs",
        "https://user@nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/Site/jobs",
        "https://nvidia.wd5.myworkdayjobs.com:8443/wday/cxs/nvidia/Site/jobs",
        "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/../adobe/Site/jobs",
        "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/%2e%2e/adobe/jobs",
        "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia//Site/jobs",
        "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/adobe/Site/jobs",  # tenant mismatch
        "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/Site/jobs?foo=bar",
        "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/Site/jobs#frag",
        "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/Site/jobs/extra",
        "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/Site/jobs\r\nX-Inject: 1",
    ],
)
def test_validate_workday_cxs_url_rejects_ssrf_and_malformed(bad_url: str) -> None:
    with pytest.raises(ValueError):
        wd.validate_workday_cxs_url(bad_url)


def test_validate_workday_listing_path() -> None:
    for bad_path in (
        "",
        "/admin/secret",
        "/job/../../other/secret",
        "/job/%2e%2e/secret",
        "/job/role?evil=1",
        "/job/role#frag",
        "/job/@evil.com",
        "https://evil.example/job/123",
    ):
        with pytest.raises(ValueError):
            wd.listing_path(bad_path)


def test_workday_apply_paths_keep_distinct_posting_references():
    paths = ["/job/City/Role_R-700002-1/apply", "/job/City/Role_R-700002/apply"]
    postings = [{"title": "Engineer", "externalPath": path} for path in paths]
    jobs = scanner.parse_jobs_from_response("workday", BOARD, {"jobPostings": postings}, 200, strict=True)
    assert [j["external_job_id"] for j in jobs] == ["R-700002-1", "R-700002"]
    assert [j["url"] for j in jobs] == [BOARD["career_url"] + path for path in paths]


def test_retained_requisitions_never_displace_observed_roles_or_become_closed_by_inference(live_env, monkeypatch):
    def refresh(ago, postings, *, complete=False, ok=True):
        jobs = scanner.parse_jobs_from_response("workday", BOARD, {"jobPostings": postings}, 200, strict=True)
        stamp = history._stamp(REF_NOW - timedelta(hours=ago))
        with monkeypatch.context() as clock:
            clock.setattr(live, "utc_now", lambda: stamp)
            live._persist_batch_results([({**BOARD, "truncated": not complete}, jobs, ok)])
        return seo.rebuild_seo_snapshot().companies["nvidia"]

    first = dict(_posting(1, "Pune", "Posted Today"), title="Software Engineer")
    old = dict(_posting(2, "Pune", "Posted Today"), title="Data Engineer")
    current = dict(_posting(3, "Pune", "Posted 2 Days Ago"), title=first["title"])
    first_url, old_url, current_url = [BOARD["career_url"] + j["externalPath"] for j in (first, old, current)]
    with TestClient(app) as client:
        refresh(20, [first, old])
        snap = refresh(6, [current])
        assert snap.total_open == 3 and [j.url for j in snap.jobs] == [current_url, old_url]
        assert snap.fresh_tier_count == snap.fresh_72h_count == snap.fresh_count == 1
        assert snap.fresh_pct == 33.3
        for grouped in ("true", "false"):
            params = {"one_per_company": grouped, "sort": "freshest"}
            data = client.get("/api/jobs", params=params).json()
            assert data["total"] == (1 if grouped == "true" else 3)
            assert data["items"][0]["url"] == current_url
            fresh = client.get("/api/jobs", params={**params, "freshness": "fresh_72h"}).json()
            assert fresh["total"] == 1 and [j["url"] for j in fresh["items"]] == [current_url]
        for path in ("/healthz", "/api/stats", "/api/stats/live?summary=true"):
            metrics = client.get(path).json()
            assert metrics["to_apply_jobs" if path == "/api/stats" else "active_jobs"] == 3
            assert metrics["fresh_72h_jobs"] == metrics["fresh_jobs"] == 1
            assert metrics["retained_jobs"] == metrics["unconfirmed_recent_jobs"] == 2
        report = client.get("/api/report").json()
        assert report["total_roles"] == 3 and report["fresh_72h_count"] == report["fresh_count"] == 1
        assert report["unconfirmed_recent_count"] == 2 and report["unknown_count"] == report["active_count"] == 0
        assert client.get("/api/jobs/hubs/india").json()["fresh_72h_count"] == 1
        assert client.get("/api/ghost-index").json()["overall_fresh_pct"] == 33.3
        assert "Unconfirmed ≤7d 2" in client.get("/report").text
        card = client.get("/report/card.png")
        for path in ("/companies/nvidia", "/jobs/india"):
            html = client.get(path).text
            assert current_url in html and old_url in html and first_url not in html
            assert "Not seen in the latest partial check" in html and "Try original link" in html
            before_cards, *cards = html.split('<article class="job-listing">')
            search = f'href="{BOARD["career_url"]}"'
            assert search in cards[1] and "Try original link" in cards[1]
            if path.startswith("/companies"):
                assert search in before_cards and search not in cards[0]
            else:
                assert search in cards[0]
        response = client.get("/api/feed.xml?company=NVIDIA&freshness=fresh_72h")
        assert [i.text for i in ET.fromstring(response.content).findall("./channel/item/link")] == [current_url]
        items = ET.fromstring(client.get("/api/feed.xml?company=NVIDIA").content).findall("./channel/item")
        assert [item.findtext("link") for item in items] == [current_url, old_url]
        assert items[0].findtext("category") == "FRESH"
        assert items[1].findtext("category") == "UNCONFIRMED"
        assert "0d" not in items[1].findtext("title") and "last seen" in items[1].findtext("title")
        assert items[1].find("pubDate") is None
        failed = refresh(3, [], ok=False)
        assert failed.total_open == 3 and failed.truncated
        assert not failed.fresh_count and not client.get("/api/stats/live?summary=true").json()["fresh_jobs"]
        assert not client.get("/api/jobs?freshness=fresh_72h").json()["total"]
        assert client.get("/api/ghost-index").json()["overall_fresh_pct"] == 0
        assert client.get("/report/card.png", headers={"If-None-Match": card.headers["etag"]}).status_code == 200
        assert "Direct Apply" not in client.get("/companies/nvidia").text
        feed = client.get("/api/feed.xml?company=NVIDIA&freshness=fresh_72h")
        assert feed.headers["etag"] != response.headers["etag"]
        assert not ET.fromstring(feed.content).findall("./channel/item")
        prior = ET.fromstring(client.get("/api/feed.xml?company=NVIDIA").content).findall("./channel/item")
        assert len(prior) == 2 and all(item.findtext("category") == "UNCONFIRMED" for item in prior)
        recovered = refresh(0, [first], complete=True)
        assert recovered.total_open == 1 and recovered.jobs[0].url == first_url
        assert client.get("/api/stats/live?summary=true").json()["fresh_jobs"] == 1
        assert "Direct Apply" in client.get("/companies/nvidia").text


@pytest.mark.parametrize(
    "loc",
    [
        "Indianapolis, IN",
        "INDIANA - VIRTUAL - IN01",
        "INDIANAPOLIS RLC",
        "Greenfield, IN",
        "Bloomington, IN",
        "Fort Wayne, IN",
        "South Bend, IN",
        "West Lafayette, IN",
        "Indio, CA",
        "Indio, California, US",
        "Remote, IN",
        "US - IN - Carmel",
        "IN, United States",
        "Hyderabad, Pakistan",
        "Delhi, NY, USA",
        "Kochi, Japan",
        "San Jose, California, US",
        "Dublin (Ireland) - Onsite",
    ],
)
def test_indiana_and_foreign_locations_never_match_india(loc: str) -> None:
    assert wd.is_india_location(loc) is False


@pytest.mark.parametrize(
    "loc",
    [
        "India, Bengaluru",
        "Bengaluru, India",
        "Bengaluru, IN",
        "BANGALORE",
        "Remote India",
        "Mumbai Remote",
        "Mumbai - WFO",
        "IND-Bangalore Electronic City - S1",
        "Hyderabad - Phoenix Aquila, India",
        "Office - India - Bangalore Bagmane Tech Park",
        "New Delhi",
        "Delhi NCR",
        "Pune, Maharashtra",
        "Noida",
        "Gurugram",
        "Chennai",
    ],
)
def test_true_india_locations_match(loc: str) -> None:
    assert wd.is_india_location(loc) is True
    assert wd.is_indiana_us(loc) is False


def test_discover_india_facets_three_tiers() -> None:
    # Tier 1: Country facet (nested inside locationMainGroup)
    facets_country = [
        {
            "facetParameter": "locationMainGroup",
            "values": [
                {
                    "facetParameter": "locationCountry",
                    "values": [
                        {"descriptor": "United States", "id": "bc33aa3152ec42d4995f4791a106ed09", "count": 400},
                        {"descriptor": "India", "id": wd.WORKDAY_INDIA_COUNTRY_ID, "count": 57},
                    ],
                }
            ],
        }
    ]
    d1 = wd.discover_india_facets(facets_country)
    assert d1.facet_mode == "country_facet"
    assert d1.applied_facets == {"locationCountry": [wd.WORKDAY_INDIA_COUNTRY_ID]}
    assert d1.expected_count == 57

    # Tier 2: Locations facet (no country facet; excludes Indianapolis, IN & Dublin)
    facets_locs = [
        {
            "facetParameter": "locationMainGroup",
            "values": [
                {
                    "facetParameter": "locations",
                    "values": [
                        {"descriptor": "Indianapolis, IN", "id": "us-in-1", "count": 12},
                        {"descriptor": "Dublin (Ireland) - Onsite", "id": "ie-1", "count": 3},
                        {"descriptor": "Bangalore, India", "id": "in-blr", "count": 88},
                        {"descriptor": "IND-Hyderabad 115 IT Park Area", "id": "in-hyd", "count": 21},
                    ],
                }
            ],
        }
    ]
    d2 = wd.discover_india_facets(facets_locs)
    assert d2.facet_mode == "locations_facet"
    assert d2.applied_facets == {"locations": ["in-blr", "in-hyd"]}
    assert d2.expected_count == 109

    # No exact facets: never trust a free-text search for "India".
    d3 = wd.discover_india_facets([{"facetParameter": "timeType", "values": []}])
    assert d3.facet_mode == "none"
    assert d3.applied_facets == {}


def _posting(i, location="Seattle", posted="Posted 30+ Days Ago"):
    return dict(
        title=f"Software Engineer {i}", locationsText=location, externalPath=f"/job/site/Engineer_R{i}", postedOn=posted
    )


def _response(total, posts, status=200, **headers):
    return httpx.Response(
        status,
        json={"total": total, "jobPostings": posts},
        headers=headers,
        request=httpx.Request("POST", BOARD["url"]),
    )


def _policy():
    return CrawlPolicy(sleep=AsyncMock(), jitter=lambda low, high: low)


def test_workday_deadline_resumes_at_india_without_replaying_global_pages(monkeypatch, caplog):
    calls = []
    timeouts = []
    timeout = asyncio.timeout
    country = {"locationCountry": [wd.WORKDAY_INDIA_COUNTRY_ID]}

    def budget(seconds):
        assert seconds == 20
        timeouts.append(timeout(seconds))
        return timeouts[-1]

    async def page(ep, address, body):
        offset = body["offset"]
        india = bool(body["appliedFacets"])
        calls.append((india, offset))
        if not india:
            return httpx.Response(200, json={
                "total": 0 if offset else 361, "jobPostings": [_posting(i) for i in range(offset, offset + 20)],
                "facets": [{"facetParameter": "locationCountry", "values": [{"id": wd.WORKDAY_INDIA_COUNTRY_ID}]}],
            }, request=httpx.Request("POST", ep.url))
        assert body["appliedFacets"] == country
        if len(timeouts) == 1:
            timeouts[-1].reschedule(asyncio.get_running_loop().time())
            await asyncio.sleep(0)
            pytest.fail("Workday attempt ignored its deadline")
        if offset:
            return _response(0, [_posting(140, "Pune")])
        return _response(21, [_posting(1, "Multiple locations"), _posting(2, "Indianapolis, IN"),
                              *[_posting(i, "Pune") for i in range(122, 140)]])

    monkeypatch.setattr(wd, "asyncio", SimpleNamespace(timeout=budget))
    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    monkeypatch.setattr(wd, "_post", page)
    policy = _policy()
    result, jobs, ok = asyncio.run(wd.fetch_board(BOARD, policy, asyncio.Semaphore(1)))
    assert ok and result["truncated"] and len(timeouts) == 2
    assert calls == [(False, i) for i in range(0, 120, 20)] + [(True, 0), (True, 0), (True, 20)]
    assert len(jobs) == len({job["external_job_id"] for job in jobs}) == 139
    assert jobs[1]["location"].endswith("India") and jobs[2]["location"] == "Seattle"
    stats = policy.metrics()["workday"]
    assert (stats["retries"], stats["boards_ok"], stats["boards_err"], stats["parse_errors"]) == (1, 1, 0, 0)
    assert "outcome=retry" in caplog.text and "window=india offset=0" in caplog.text
    assert "reason=timeout" in caplog.text and "outcome=terminal" not in caplog.text


@pytest.mark.parametrize("stage,reason", [
    ("transport", "request_timeout"), ("transport", "unexpected_encoding"),
    ("json", "invalid_json"), ("envelope", "invalid_envelope"), ("envelope", "invalid_total"),
    ("pagination", "changed_total"), ("pagination", "invalid_offset"), ("pagination", "invalid_count"),
    ("rows", "invalid_path"), ("rows", "invalid_title"), ("rows", "invalid_row"),
])
def test_interrupted_workday_window_only_keeps_validated_pages(monkeypatch, caplog, stage, reason):
    offsets = []

    async def page(ep, address, body):
        offset = body["offset"]
        offsets.append(offset)
        if not offset:
            return _response(22, [_posting(i) for i in range(20)])
        if reason == "request_timeout":
            raise httpx.ReadTimeout("private-marker")
        if reason == "unexpected_encoding":
            return await wd._read_page(ep.url, 200, {"content-encoding": "private-marker"}, AsyncMock())
        if reason == "invalid_json":
            return httpx.Response(200, content=b'{"private-marker"', request=httpx.Request("POST", ep.url))
        bad = {"total": 22, "jobPostings": [_posting(20), _posting(21)]}
        if reason == "invalid_envelope":
            bad["jobPostings"] = {"private-marker": True}
        elif reason == "invalid_total":
            bad["total"] = "private-marker"
        elif reason == "changed_total":
            bad["total"] = 910203
        elif reason == "invalid_offset":
            bad["offset"] = 910203
        elif reason == "invalid_count":
            bad["jobPostings"].append(_posting(22))
        elif reason == "invalid_path":
            bad["jobPostings"][1]["externalPath"] = "/job/../private-marker"
        elif reason == "invalid_title":
            bad["jobPostings"][1]["title"] = ["private-marker"]
        else:
            bad["jobPostings"][1] = "private-marker"
        return httpx.Response(200, json=bad, request=httpx.Request("POST", ep.url))

    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    monkeypatch.setattr(wd, "_post", page)
    policy = _policy()
    result, jobs, ok = asyncio.run(wd.fetch_board({**BOARD, "india_applied_facets": {}}, policy, asyncio.Semaphore(1)))
    attempts = 3 if reason == "request_timeout" else 2
    assert offsets == [0] + [20] * attempts
    assert not ok and result["truncated"] and [j["external_job_id"] for j in jobs] == [f"R{i}" for i in range(20)]
    stats = policy.metrics()["workday"]
    assert (stats["boards_ok"], stats["boards_err"], stats["last_good_at"]) == (0, 1, None)
    assert (stats["retries"], stats["parse_errors"]) == (attempts - 1, 0 if reason == "request_timeout" else 2)
    assert caplog.text.count("outcome=retry") == attempts - 1 and caplog.text.count("outcome=terminal") == 1
    assert caplog.text.count(f"window=global offset=20 stage={stage} reason={reason} validated=20") == attempts
    assert all(s not in caplog.text for s in ("private-marker", "910203", "myworkdayjobs", "192.0.2.1", "Software Engineer"))


def test_workday_retries_log_the_current_rule_without_exposing_the_rejected_value(monkeypatch, caplog):
    pages = [_response(1, [{"title": "private-marker"}]), _response(1, [{"externalPath": "/job/private-marker_R1"}])]
    for response in pages:
        with pytest.raises(ValueError, match="^Invalid ATS payload$"):
            scanner.parse_jobs_from_response("workday", BOARD, response.json(), 200, strict=True)
    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    monkeypatch.setattr(wd, "_post", AsyncMock(side_effect=pages))
    _, jobs, ok = asyncio.run(wd.fetch_board(BOARD, _policy(), asyncio.Semaphore(1)))
    assert not ok and not jobs
    assert "outcome=retry attempt=1 window=global offset=0 stage=rows reason=invalid_path" in caplog.text
    assert "outcome=terminal attempt=2 window=global offset=0 stage=rows reason=invalid_title" in caplog.text
    assert "private-marker" not in caplog.text


def test_retry_cannot_authorize_closure_even_when_totals_match(monkeypatch):
    board = {**BOARD, "india_applied_facets": {}}
    requests = AsyncMock(side_effect=[_response(21, [_posting(i) for i in range(20)]),
                                      _response(21, [{"title": "Missing path"}]), _response(0, [_posting(20)])])
    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    monkeypatch.setattr(wd, "_post", requests)
    policy = _policy()
    result, jobs, ok = asyncio.run(wd.fetch_board(board, policy, asyncio.Semaphore(1)))
    assert ok and result["truncated"] and len(jobs) == 21
    assert [call.args[2]["offset"] for call in requests.await_args_list] == [0, 20, 20]
    stats = policy.metrics()["workday"]
    assert stats["retries"] == stats["parse_errors"] == 1 and not stats["boards_err"]


@pytest.mark.parametrize("total,rows", [(None, []), (10, []), (1, [{}]), (1, [{"title": "No URL"}])])
def test_unusable_workday_sample_is_not_an_empty_success(monkeypatch, total, rows):
    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    monkeypatch.setattr(wd, "_post", AsyncMock(return_value=_response(total, rows)))
    policy = _policy()
    result, jobs, ok = asyncio.run(wd.fetch_board({**BOARD, "india_applied_facets": {}}, policy, asyncio.Semaphore(1)))
    assert not ok and not result["truncated"] and not jobs and policy.metrics()["workday"]["boards_err"] == 1


@pytest.mark.parametrize("challenge", [True, False])
def test_late_workday_challenge_and_rate_limit_do_not_bypass_policy(monkeypatch, caplog, challenge):
    offsets = []

    async def page(ep, address, body):
        offsets.append(body["offset"])
        if not body["offset"]:
            return _response(21, [_posting(i) for i in range(20)])
        if challenge:
            return _response(0, [], 200, **{"cf-mitigated": "challenge"})
        return _response(0, [], 429, **{"Retry-After": "4"})

    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    monkeypatch.setattr(wd, "_post", page)
    policy = _policy()
    _, jobs, ok = asyncio.run(wd.fetch_board(BOARD, policy, asyncio.Semaphore(1)))
    assert not ok and not jobs and offsets == [0] + [20] * (1 if challenge else 3)
    stats = policy.metrics()["workday"]
    assert stats["boards_err"] == 1 and stats["cooldown_tripped"] == challenge
    assert ("reason=challenge" if challenge else "reason=rate_limited") in caplog.text
    assert ("status=200" if challenge else "status=429") in caplog.text
    assert caplog.text.count("outcome=terminal") == 1
    assert [c.args[0] for c in policy.sleep.await_args_list if c.args[0] >= 1] == ([] if challenge else [4, 4])


def test_rejection_after_four_pages_logs_only_status_and_does_not_publish_prefix(monkeypatch, caplog):
    offsets = []

    async def page(ep, address, body):
        offset = body["offset"]
        offsets.append(offset)
        if offset == 80:
            return httpx.Response(403, text="private-marker", request=httpx.Request("POST", ep.url))
        return _response(100, [_posting(i) for i in range(offset, offset + 20)])

    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    monkeypatch.setattr(wd, "_post", page)
    policy = _policy()
    source, jobs, ok = asyncio.run(wd.fetch_board(BOARD, policy, asyncio.Semaphore(1)))
    assert not ok and not jobs and not source["truncated"] and offsets == [0, 20, 40, 60, 80]
    stats = policy.metrics()["workday"]
    assert "reason=rejected validated=80 status=403" in caplog.text
    assert stats["http_statuses"] == {"403": 1} and stats["failed"] == 1 and not stats["partial"]
    assert not any(text in caplog.text for text in ("private-marker", "192.0.2.1", "myworkdayjobs", "Software Engineer"))


@pytest.mark.parametrize("facet_stub", [False, True])
def test_workday_stubs_preserve_jobs_and_raw_page_offsets(monkeypatch, facet_stub):
    board = next(b for b in BOARDS if b["name"] == "Salesforce")
    offsets = []

    async def page(ep, address, body):
        india = bool(body["appliedFacets"])
        offset = body["offset"]
        if india != facet_stub:
            return _response(0, []) if india else _response(21, [_posting(i) for i in range(offset, min(21, offset + 20))])
        offsets.append(offset)
        posts = [_posting(i, "Bengaluru") for i in range(offset, min(21, offset + 20))]
        if not offset:
            posts[3] = {"bulletFields": ["JR350272"]}
        return _response(21, posts)

    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="8.8.8.8"))
    monkeypatch.setattr(wd, "_post", page)
    result, jobs, ok = asyncio.run(wd.fetch_board(board, _policy(), asyncio.Semaphore(1)))
    assert ok and result["truncated"] and offsets == [0, 20]
    expected = {f"R{i}" for i in range(21) if facet_stub or i != 3}
    assert {j["external_job_id"] for j in jobs} == expected


def test_local_workday_stub_preserves_later_pages_without_authorizing_closures(monkeypatch):
    async def page(client, method, url, *, json, timeout):
        if not json["offset"]:
            return _response(21, [{"bulletFields": ["JR350272"]}, *[_posting(i) for i in range(19)]])
        return _response(21, [_posting(20)])

    monkeypatch.setattr(scanner, "pinned_request", page)
    cfg = {"type": "workday", "url": BOARD["url"]}

    async def fetch():
        async with httpx.AsyncClient(trust_env=False) as client:
            return await scanner.fetch_feed(client, {}, asyncio.Semaphore(1), BOARD, cfg, _policy())

    _, _, jobs, complete = asyncio.run(fetch())
    assert not complete and len(jobs) == 20 and jobs[-1]["external_job_id"] == "R20"
    for invalid in ({"title": "Engineer"}, {"externalPath": "/job/Engineer_R1"}):
        with pytest.raises(ValueError, match="Invalid ATS payload"):
            scanner.parse_jobs_from_response("workday", cfg, {"jobPostings": [invalid]}, 200, strict=True)


def test_catalog_and_exact_facet_window(live_env, tmp_path, monkeypatch):
    assert len({b["url"] for b in BOARDS}) == 35
    assert all(wd.parse_workday_cxs_url(b["url"]).tenant == b["slug"] and b["india_applied_facets"] for b in BOARDS)
    calls = []

    async def page(ep, address, body):
        calls.append(body)
        assert address == "8.8.8.8"
        if body["appliedFacets"]:
            assert body["appliedFacets"] == BOARD["india_applied_facets"]
            return _response(
                3, [_posting(1, "Multiple locations"), _posting(121, "Bengaluru"), _posting(122, "Indianapolis, IN")]
            )
        return _response(2000, [_posting(i) for i in range(body["offset"], body["offset"] + 20)])

    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="8.8.8.8"))
    monkeypatch.setattr(wd, "_post", page)
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"boards": [BOARD], "allowed_hosts": [httpx.URL(BOARD["url"]).host]}))
    with TestClient(app) as client:
        live._persist_batch_results(
            [
                (
                    BOARD,
                    scanner.parse_jobs_from_response(
                        "workday", BOARD, {"jobPostings": [_posting(999)]}, 200, strict=True
                    ),
                    True,
                )
            ]
        )
        stats = asyncio.run(live.refresh_live_index(catalog_path=catalog, policy=_policy()))
        assert stats["boards_ok"] == 1 and stats["jobs_indexed"] == 121
        assert [c["offset"] for c in calls] == [0, 20, 40, 60, 80, 100, 0]
        assert all(c["searchText"] == "" for c in calls)
        assert client.get("/api/jobs?loc=india").json()["total"] == 2
        assert client.get("/api/jobs").json()["total"] == 122  # Unseen role was not closed.
        assert all(item["age_clamped"] and not item["first_published_at"]
                   for item in client.get("/api/jobs?loc=india").json()["items"])
        assert "30+d" in client.get("/api/feed.xml").text
        assert "30+d" in client.get("/companies/nvidia").text
        snap = seo.get_seo_snapshot()
        assert snap.companies["nvidia"].truncated and not snap.freshest and not snap.longest_sitting
        assert next(p for p in snap.report.platforms if p.ats_type == "workday").board_count == 0
        assert (
            client.post(
                "/api/check-url", json={"url": BOARD["url"]}, headers={"Origin": "https://testserver"}
            ).status_code
            == 422
        )


@pytest.mark.parametrize(("total", "partial"), [(1, False), (2, True), (None, True), (2000, True)])
def test_unknown_capped_and_short_pages_are_not_complete(monkeypatch, total, partial):
    board = {**BOARD, "india_applied_facets": {}}
    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="8.8.8.8"))
    monkeypatch.setattr(wd, "_post", AsyncMock(return_value=_response(total, [_posting(1)])))
    result, jobs, ok = asyncio.run(wd.fetch_board(board, _policy(), asyncio.Semaphore(1)))
    assert ok and result["truncated"] is partial and len(jobs) == 1


def test_pinned_httpx_and_mixed_dns(monkeypatch):
    monkeypatch.setattr(wd, "AsyncSession", None)
    addresses = ["8.8.8.8", "169.254.169.254"]
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *a, **kw: [(socket.AF_INET, 1, 6, "", (ip, 443)) for ip in addresses]
    )
    calls = []
    factory = httpx.AsyncClient

    def send(request):
        calls.append(request)
        return _response(1, [_posting(1)])

    def client(**kw):
        assert kw["trust_env"] is kw["follow_redirects"] is False
        return factory(transport=httpx.MockTransport(send), **kw)

    monkeypatch.setattr(wd.httpx, "AsyncClient", client)
    assert not asyncio.run(wd.fetch_board(BOARD, _policy(), asyncio.Semaphore(1)))[2] and not calls
    addresses.pop()
    assert asyncio.run(wd.fetch_board(BOARD, _policy(), asyncio.Semaphore(1)))[2]
    assert len(calls) == 2
    for req in calls:
        assert req.url.host == "8.8.8.8" and req.method == "POST"
        assert req.headers["host"] == req.extensions["sni_hostname"] == httpx.URL(BOARD["url"]).host


@pytest.mark.parametrize("curl", [True, False])
@pytest.mark.parametrize("declared", [True, False])
def test_pinned_stream_aborts_before_buffering_oversize(monkeypatch, curl, declared):
    ep = wd.parse_workday_cxs_url(BOARD["url"])
    options = SimpleNamespace(RESOLVE=1, PROXY=2, MAXFILESIZE=3)
    monkeypatch.setattr(wd, "CurlOpt", options, raising=False)
    monkeypatch.setattr(wd, "CurlError", OSError, raising=False)
    monkeypatch.setattr(wd, "MAX_PAGE_BYTES", 8)
    reads = []
    closed = []

    async def chunks():
        reads.append(1)
        yield b"12345678"
        reads.append(2)
        yield b"9"
        pytest.fail("stream read after overflow")

    class Session:
        def __init__(self, **kw):
            assert kw["trust_env"] is False
            if curl:
                opts = kw["curl_options"]
                assert opts[options.RESOLVE] == [f"{ep.host}:443:[2606:4700:4700::1111]".encode()]
                assert kw["verify"] and opts[options.PROXY] == b"" and opts[options.MAXFILESIZE] == 8
                assert kw["allow_redirects"] is False
            else:
                assert kw["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        @asynccontextmanager
        async def stream(self, method, url, **kw):
            assert method == "POST"
            if curl:
                assert url == ep.url and not kw["allow_redirects"] and kw["timeout"] <= 6
            else:
                assert kw["follow_redirects"] is False and kw["extensions"]["sni_hostname"] == ep.host
            try:
                yield SimpleNamespace(status_code=200, headers={"content-length": "9"} if declared else {},
                                      aiter_content=chunks, aiter_bytes=chunks)
            finally:
                closed.append(True)

    monkeypatch.setattr(wd, "AsyncSession", Session if curl else None)
    monkeypatch.setattr(httpx, "AsyncClient", Session)
    with pytest.raises(Oversized):
        asyncio.run(wd._post(ep, "2606:4700:4700::1111", {}))
    assert reads == ([] if declared else [1, 2])
    assert closed == [True]


def test_cluster_serialization_retry_and_challenge_isolation(monkeypatch):
    policy = _policy()
    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="8.8.8.8"))
    active = set()
    calls = []

    async def page(ep, address, body):
        assert ep.wd_cluster not in active
        active.add(ep.wd_cluster)
        await asyncio.sleep(0)
        active.remove(ep.wd_cluster)
        calls.append(ep.tenant)
        if ep.tenant == "nvidia":
            return _response(0, [], 429, **{"Cf-Mitigated": "challenge"})
        if calls.count(ep.tenant) == 1:
            return _response(0, [], 429, **{"Retry-After": "2"})
        return _response(0, [])

    monkeypatch.setattr(wd, "_post", page)

    async def run():
        sem = asyncio.Semaphore(4)
        return await asyncio.gather(*(wd.fetch_board(b, policy, sem) for b in BOARDS[:3]))

    results = asyncio.run(run())
    assert [ok for _, _, ok in results] == [False, False, True]
    assert calls.count("nvidia") == 1 and "adobe" not in calls and calls.count("salesforce") == 2
    policy.sleep.assert_awaited_once_with(2)
    assert policy.metrics()["workday"]["skipped"] == 1


def test_transient_errors_back_off_and_open_circuit(monkeypatch):
    policy = _policy()
    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="8.8.8.8"))
    send = AsyncMock(return_value=_response(0, [], 503))
    monkeypatch.setattr(wd, "_post", send)

    async def run():
        for _ in range(4):
            assert not (await wd.fetch_board(BOARD, policy, asyncio.Semaphore(1)))[2]

    asyncio.run(run())
    assert send.await_count == 9 and policy.metrics()["workday"]["skipped"] == 1
    assert [c.args[0] for c in policy.sleep.await_args_list] == [0.25, 0.5] * 3


def test_mixed_workday_cluster_outage_counts_only_requested_boards(live_env, monkeypatch):
    clusters = [1] * 13 + [5] * 13 + [3] * 3 + [2] * 2 + [12] * 4
    boards = [dict(ats_type="workday", name=f"Fixture {i}", slug=f"fixture{i}",
                   url=f"https://fixture{i}.wd{cluster}.myworkdayjobs.com/wday/cxs/fixture{i}/Site/jobs")
              for i, cluster in enumerate(clusters)]
    calls = []

    async def page(ep, address, body):
        calls.append(ep.tenant)
        if ep.wd_cluster == "wd1":
            return _response(0, [], 403, **{"cf-mitigated": "challenge"})
        if ep.wd_cluster == "wd12":
            return _response(2, [_posting(1)])
        return _response(0, [], 403)

    monkeypatch.setattr(live, "load_public_catalog", lambda *_: list(boards))
    monkeypatch.setitem(live.LIVE_INDEX_STATE, "by_ats", {})
    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    monkeypatch.setattr(wd, "_post", page)
    result = asyncio.run(live.refresh_live_index(policy=_policy()))
    assert len(calls) == len(set(calls)) == 23
    metrics = result["by_ats"]["workday"]
    assert metrics["boards_err"] == 19 and metrics["skipped"] == 12
    assert metrics["total"] == 35 and metrics["attempted"] == 23 and not metrics["retries"]
    assert metrics["http_statuses"] == {"403": 19} and not metrics["last_good_at"]
    assert (metrics["complete"], metrics["partial"], metrics["failed"], metrics["skipped"]) == (0, 4, 19, 12)
    assert result["jobs_indexed"] == 4


def test_cooldown_skips_keep_last_attempt_and_get_a_turn_next_scan(live_env, tmp_path, monkeypatch):
    boards = [b for b in BOARDS if wd.parse_workday_cxs_url(b["url"]).wd_cluster == "wd5"][:4]
    other = next(b for b in BOARDS if wd.parse_workday_cxs_url(b["url"]).wd_cluster == "wd12")
    catalog = tmp_path / "catalog.json"
    selected = [boards[0], other, *boards[1:]]
    catalog.write_text(json.dumps({"boards": selected, "allowed_hosts": [httpx.URL(b["url"]).host for b in selected]}))
    live.initialize_public_index(selected)
    first = history._stamp(REF_NOW - timedelta(hours=24))
    monkeypatch.setattr(live, "utc_now", lambda: first)
    live._persist_batch_results([(b, [dict(title="Data Engineer", location="Pune",
                                          url=b["career_url"] + "/job/Pune/Role_R1")], True) for b in boards])
    calls = []

    async def limited(ep, address, body):
        calls.append(ep.tenant)
        if ep.wd_cluster == "wd5":
            return _response(0, [], 429, **{"cf-mitigated": "challenge"})
        return _response(0, [])

    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    monkeypatch.setattr(wd, "_post", limited)
    for turn in range(4):
        stamp = history._stamp(REF_NOW - timedelta(hours=18 - 6 * turn))
        monkeypatch.setattr(live, "utc_now", lambda stamp=stamp: stamp)
        policy = _policy()
        result = asyncio.run(live.refresh_live_index(catalog_path=catalog, policy=policy, concurrency=1))
        metrics = result["by_ats"]["workday"]
        assert (metrics["boards_ok"], metrics["boards_err"], metrics["skipped"], metrics["retries"]) == (1, 1, 3, 0)
        assert metrics["total"] == 5 and metrics["attempted"] == 2
        assert metrics["cooldown_tripped"] and len(calls) == 2 * (turn + 1)
        with closing(get_conn()) as conn:
            assert conn.execute("SELECT COUNT(*) FROM jobs WHERE status='NEW' AND last_seen_at=?", (first,)).fetchone()[0] == 4
            assert conn.execute("SELECT COUNT(*) FROM companies WHERE last_checked_at=?", (stamp,)).fetchone()[0] == 2
            assert conn.execute("SELECT COUNT(*) FROM companies WHERE health_ok=0 AND fail_streak>0").fetchone()[0] == turn + 1
            assert conn.execute("SELECT COUNT(*) FROM companies WHERE check_status='skipped'").fetchone()[0] == 3
    assert calls.count(other["slug"]) == 4
    assert sorted(name for name in calls if name != other["slug"]) == sorted(b["slug"] for b in boards)
    calls.clear()
    priority = frozenset([boards[-1]["name"]])
    result = asyncio.run(live.refresh_live_index(catalog_path=catalog, policy=_policy(), max_boards=2,
                                                priority_boards=priority))
    assert result["boards_total"] == 2 and calls == [boards[-1]["slug"]]


@pytest.mark.parametrize("previous_partial", [False, True])
def test_unchanged_workday_observations_survive_a_partial_restore(empty_db, live_env, tmp_path, monkeypatch, previous_partial):
    first = history._stamp(REF_NOW - timedelta(hours=22))
    old = history._stamp(REF_NOW - timedelta(hours=16))
    current = history._stamp(REF_NOW)
    postings = [_posting(1, posted="Posted Today"), _posting(2, posted="Posted Today")]
    postings[1]["externalPath"] = "/job/Pune/Engineer_R-700002-1/apply"
    monkeypatch.setenv("GHOSTLESS_HISTORY_DATABASE_URL", empty_db._url)
    with TestClient(app) as client:
        durable = history.get_history_db()
        for stamp, rows, partial in ((first, postings, previous_partial), (old, postings, previous_partial),
                                     (current, postings[1:], True)):
            board = {**BOARD, "truncated": partial}
            monkeypatch.setattr(live, "utc_now", lambda stamp=stamp: stamp)
            jobs = scanner.parse_jobs_from_response("workday", board, {"jobPostings": rows}, 200, strict=True)
            batch = [(board, jobs, True)]
            live._persist_batch_results(batch)
            history.sync_board_batch_to_history(durable, batch, now=REF_NOW)
        monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "restored.db"))
        live.initialize_public_index([BOARD])
        history.hydrate_sqlite_from_history(durable, now=REF_NOW)
        snap = seo.rebuild_seo_snapshot().companies[seo.canonical_slug(BOARD["name"])]
        assert snap.total_open == 2 and not snap.health_ok and snap.truncated
        items = client.get("/api/jobs", params={"company": BOARD["name"], "sort": "freshest"}).json()["items"]
        assert [j["last_seen_at"] for j in items] == [current, old]
        assert [j["days_open"] for j in items] == [0, 0]  # Both reported Today at their respective observations.
        assert [j["source_retained"] for j in items] == [0, 1] and snap.fresh_count == 1
        assert items[0]["url"].endswith("_R-700002-1/apply")
        assert all(j["first_seen_at"] == first and not j["first_published_at"] and not j["updated_at"] for j in items)
        feed = ET.fromstring(client.get("/api/feed.xml", params={"company": BOARD["name"]}).content)
        assert [(item.findtext("link"), item.findtext("category")) for item in feed.findall("./channel/item")] == [
            (items[0]["url"], "FRESH"), (items[1]["url"], "UNCONFIRMED")]


def test_exhausted_workday_prefix_is_an_error_but_observations_survive_recovery(empty_db, live_env, tmp_path, monkeypatch):
    board = {**BOARD, "india_applied_facets": {}}
    cluster = wd.parse_workday_cxs_url(board["url"]).wd_cluster
    peer = next(b for b in BOARDS if wd.parse_workday_cxs_url(b["url"]).wd_cluster != cluster)
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"boards": [board, peer], "allowed_hosts": [httpx.URL(b["url"]).host for b in (board, peer)]}))
    monkeypatch.setenv("GHOSTLESS_HISTORY_DATABASE_URL", empty_db._url)
    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    old, current, later = [history._stamp(REF_NOW - timedelta(hours=h)) for h in (12, 6, 0)]
    jobs = [_posting(i, "Pune", "Posted Today") for i in range(21)]
    prior = [jobs[0], _posting(99, "Pune", "Posted Today")]
    broken = True

    async def page(ep, address, body):
        if ep.tenant == peer["slug"]:
            return _response(1, [_posting(1)])
        if not body["offset"]:
            return _response(21, jobs[:20])
        if broken:
            raise TimeoutError
        return _response(0, jobs[20:])

    monkeypatch.setattr(wd, "_post", page)
    with TestClient(app) as client:
        durable = history.get_history_db()
        monkeypatch.setattr(live, "utc_now", lambda: old)
        batch = [(board, scanner.parse_jobs_from_response("workday", board, {"jobPostings": prior}, 200, strict=True), True)]
        live._persist_batch_results(batch)
        history.sync_board_batch_to_history(durable, batch, now=REF_NOW)
        monkeypatch.setattr(live, "utc_now", lambda: current)
        result = asyncio.run(live.refresh_live_index(catalog_path=catalog, policy=_policy()))
        stats = client.get("/healthz").json()["indexing"]["by_ats"]["workday"]
        assert (result["boards_ok"], result["boards_err"], result["jobs_indexed"]) == (1, 1, 21)
        assert (stats["boards_ok"], stats["boards_err"], stats["retries"]) == (1, 1, 2)
        assert (stats["complete"], stats["partial"], stats["partial_errors"], stats["failed"]) == (1, 1, 1, 0)
        version = client.get("/healthz").json()["indexing"]["inventory"]
        assert version["partial_boards"] == version["partial_errors"] == 1 and version["failed_boards"] == 0
        assert seo.get_seo_snapshot().companies[seo.canonical_slug(peer["name"])].health_ok
        with durable.read_tx() as tx:
            state = tx.one("SELECT health_ok, truncated, last_ok_at FROM board_crawl_state WHERE company_name=?", (board["name"],))
            assert state == {"health_ok": 0, "truncated": 1, "last_ok_at": old}
            assert not tx.one("SELECT 1 FROM job_observations WHERE disappeared_at IS NOT NULL")
        monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "restored.db"))
        live.initialize_public_index([board, peer])
        history.hydrate_sqlite_from_history(durable, now=REF_NOW)
        params = {"company": board["name"], "sort": "freshest"}
        rows = client.get("/api/jobs", params=params).json()["items"]
        assert [job["last_seen_at"] for job in rows] == [current] * 20 + [old]
        assert all(job["source_truncated"] and not job["first_published_at"] for job in rows)
        rss = ET.fromstring(client.get("/api/feed.xml", params=params).content)
        assert [item.text for item in rss.findall("./channel/item/category")] == ["FRESH"] * 20 + ["UNCONFIRMED"]
        broken = False
        monkeypatch.setattr(live, "utc_now", lambda: later)
        for expected_new in (1, 0):
            result = asyncio.run(live.refresh_live_index(catalog_path=catalog, policy=_policy()))
            assert not result["boards_err"] and result["new_jobs"] == expected_new
            rows = client.get("/api/jobs", params=params).json()["items"]
            assert len(rows) == len({j["job_hash"] for j in rows}) == 21
            assert all(j["source_health_ok"] and j["last_seen_at"] == later for j in rows)
            assert not any(j["url"].endswith("_R99") for j in rows)


@pytest.mark.parametrize(
    ("label", "days", "tier"),
    [
        ("Posted Today", 0, "FRESH"),
        ("Posted Yesterday", 1, "FRESH"),
        ("Posted 7 Days Ago", 7, "ACTIVE"),
        ("Posted 30+ Days Ago", 30, "AGING"),
        ("", None, "UNKNOWN"),
        ("Rolling", None, "UNKNOWN"),
    ],
)
def test_relative_labels_are_not_publication_dates(label, days, tier):
    parsed = wd.parse_workday_posted_on(label)
    signal = compute_ghost_xray(
        "",
        "",
        history._stamp(REF_NOW),
        now=REF_NOW,
        age_days_fallback=parsed.age_days_fallback,
        age_clamped=parsed.age_clamped,
    )
    assert signal["days_open"] == days and signal["freshness_tier"] == tier
    assert not signal["first_published_at"] and not signal["updated_at"]


def test_workday_floor_persists_and_advances_only_from_first_clamp(empty_db, live_env, monkeypatch, tmp_path):
    empty_db.migrate()
    live.initialize_public_index([BOARD])
    for ago in (25, 16, 0):
        when = REF_NOW - timedelta(days=ago)
        monkeypatch.setattr(live, "utc_now", lambda when=when: history._stamp(when))
        posts = [_posting(1), _posting(2, posted="Posted Today" if ago else "Posted 30+ Days Ago")]
        jobs = scanner.parse_jobs_from_response("workday", BOARD, {"jobPostings": posts}, 200, strict=True)
        batch = [({**BOARD, "truncated": True}, jobs, True)]
        live._persist_batch_results(batch)
        history.sync_board_batch_to_history(empty_db, batch, now=when)
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "restored.db"))
    live.initialize_public_index([BOARD])
    assert history.hydrate_sqlite_from_history(empty_db, now=REF_NOW) == 0
    with closing(get_conn()) as conn:
        one, two = conn.execute("SELECT * FROM jobs ORDER BY external_job_id").fetchall()
        assert one["days_open"] == 55 and one["freshness_tier"] == "GHOST"
        assert two["days_open"] == 30 and two["freshness_tier"] == "AGING"
        assert not one["first_published_at"] and not one["updated_at"]
        assert one["first_seen_at"] == one["age_floor_since"] and two["age_floor_since"] == history._stamp(REF_NOW)
    assert seo.rebuild_seo_snapshot().companies["nvidia"].median_days_open is None


def _crawl(empty_db, monkeypatch, when, labels):
    monkeypatch.setattr(live, "utc_now", lambda: history._stamp(when))
    posts = [_posting(i, "Hyderabad", label) for i, label in labels.items()]
    jobs = scanner.parse_jobs_from_response("workday", BOARD, {"jobPostings": posts}, 200, strict=True)
    batch = [({**BOARD, "truncated": True}, jobs, True)]
    live._persist_batch_results(batch)
    history.sync_board_batch_to_history(empty_db, batch, now=when)


def _rows():
    with closing(get_conn()) as conn:
        return {r["external_job_id"]: dict(r) for r in conn.execute("SELECT * FROM jobs")}


def test_first_sighting_bounds_a_younger_relative_label_of_the_same_id(empty_db, live_env, monkeypatch, tmp_path):
    # Live finding: a partial Workday board said "Posted Yesterday" for an ID first seen 146.9 hours earlier.
    empty_db.migrate()
    live.initialize_public_index([BOARD])
    earlier = REF_NOW - timedelta(hours=146.9)
    _crawl(empty_db, monkeypatch, earlier, {1: "Posted Today", 3: "Posted 7 Days Ago"})
    _crawl(empty_db, monkeypatch, REF_NOW, {1: "Posted Yesterday", 2: "Posted Yesterday", 3: "Posted 13 Days Ago"})
    url = {i: BOARD["career_url"] + _posting(i)["externalPath"] for i in (1, 2, 3)}
    for restored in (False, True):
        if restored:
            monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "restored.db"))
            live.initialize_public_index([BOARD])
            # Restoring later is not another observation: the bound stays measured to the last sighting.
            assert history.hydrate_sqlite_from_history(empty_db, now=REF_NOW + timedelta(days=2)) == 2 * 86400
        rows = _rows()
        stale, new, older = rows["R1"], rows["R2"], rows["R3"]
        assert stale["first_seen_at"] == stale["age_floor_since"] == history._stamp(earlier)
        assert (stale["days_open"], stale["freshness_tier"], stale["date_known"]) == (6, "ACTIVE", 1)
        assert not stale["first_published_at"] and not stale["updated_at"]
        assert stale["ghost_reason"] == "At least 6d (first seen 6d ago; relative label 1d)"
        assert (new["days_open"], new["freshness_tier"], new["age_floor_since"]) == (1, "FRESH", "")
        assert (older["days_open"], older["freshness_tier"], older["age_floor_since"]) == (13, "ACTIVE", "")
        with TestClient(app) as client:
            for freshness in ("1d", "3d", "7d"):
                found = client.get("/api/jobs", params={"company": BOARD["name"], "freshness": freshness}).json()
                assert [j["url"] for j in found["items"]] == [url[2]]
            items = {j["url"]: j for j in client.get("/api/jobs", params={"company": BOARD["name"]}).json()["items"]}
            assert items[url[1]]["age_clamped"] and items[url[1]]["days_open"] == 6
            assert not items[url[2]]["age_clamped"] and items[url[2]]["freshness_tier"] == "FRESH"
            assert client.get("/healthz").json()["fresh_jobs"] == 1
    with empty_db.read_tx() as tx:
        durable = tx.one("SELECT days_open, freshness_tier, age_floor_since FROM job_observations WHERE external_job_id='R1'")
    assert durable == {"days_open": 6, "freshness_tier": "ACTIVE", "age_floor_since": history._stamp(earlier)}


def test_first_sighting_floor_never_becomes_a_30_plus_anchor(empty_db, live_env, monkeypatch):
    empty_db.migrate()
    live.initialize_public_index([BOARD])
    for ago, label in ((10, "Posted Today"), (5, "Posted Today"), (0, "Posted 30+ Days Ago")):
        _crawl(empty_db, monkeypatch, REF_NOW - timedelta(days=ago), {1: label})
        row = _rows()["R1"]
        if ago == 5:
            assert (row["days_open"], row["age_floor_since"]) == (5, row["first_seen_at"])
    assert (row["days_open"], row["freshness_tier"], row["age_floor_since"]) == (30, "AGING", history._stamp(REF_NOW))


def test_stored_relative_ages_contradicted_by_first_sighting_are_repaired(live_env, monkeypatch):
    from jobos.db import init_db

    live.initialize_public_index([BOARD])
    seen = REF_NOW - timedelta(hours=116.4)
    for i, label in ((1, "Posted Yesterday"), (2, "Posted 7 Days Ago")):
        stamp = history._stamp(REF_NOW - timedelta(hours=10) if i == 2 else seen)
        monkeypatch.setattr(live, "utc_now", lambda stamp=stamp: stamp)
        jobs = scanner.parse_jobs_from_response("workday", BOARD, {"jobPostings": [_posting(i, posted=label)]}, 200, strict=True)
        live._persist_batch_results([({**BOARD, "truncated": True}, jobs, True)])
    with closing(get_conn()) as conn, conn:
        # A row written before the fix kept the latest label's age and tier.
        conn.execute("UPDATE jobs SET last_seen_at=?, days_open=1, age_days=1, freshness_tier='FRESH' WHERE external_job_id='R1'",
                     (history._stamp(REF_NOW),))
    init_db()
    rows = _rows()
    assert (rows["R1"]["days_open"], rows["R1"]["freshness_tier"]) == (4, "ACTIVE")
    assert rows["R1"]["age_floor_since"] == rows["R1"]["first_seen_at"] == history._stamp(seen)
    assert (rows["R2"]["days_open"], rows["R2"]["freshness_tier"], rows["R2"]["age_floor_since"]) == (7, "ACTIVE", "")
    init_db()
    assert _rows() == rows


def test_first_sighting_bound_uses_the_observation_not_a_delayed_write(live_env):
    # Live replay: first seen 2026-12-24T19:47:17Z, observed 2026-12-29T16:11:04Z, written at 20:05Z.
    checked = REF_NOW - timedelta(hours=3, minutes=54)
    first = checked - timedelta(days=4, hours=20, minutes=23, seconds=47)
    live.initialize_public_index([BOARD])
    for stamp, label in ((first, "Posted Today"), (checked, "Posted Yesterday")):
        jobs = scanner.parse_jobs_from_response("workday", BOARD, {"jobPostings": [_posting(1, posted=label)]}, 200, strict=True)
        live._persist_batch_results([({**BOARD, "truncated": True}, jobs, True)], checked_at=history._stamp(stamp))
    row = _rows()["R1"]
    assert (row["days_open"], row["freshness_tier"], row["age_floor_since"]) == (4, "ACTIVE", history._stamp(first))
    assert row["last_seen_at"] == history._stamp(checked)


def test_listing_page_states_a_first_sighting_lower_bound():
    card = SimpleNamespace(days_open=6, freshness_tier="ACTIVE", _published="", _updated="", age_clamped=True,
                           _workday_label="Posted Yesterday", _observed="2026-12-29")
    tone, label, text = seo._listing_signal(card)
    assert (tone, label) == ("unknown", "MINIMUM · 6+d")
    assert text == ("Workday reported about 1d on 2026-12-29, but Ghostless first saw this listing ID "
                    "at least 6d before then. Publication date unconfirmed.")


def _public_fit(row, days, tier):
    score, label, _, _, reasons = scanner.score_public_job({"tier": row["tier"]}, row["title"], row["location"], "workday",
                                                           days_open=days, freshness_tier=tier)
    return {"fit_score": score, "fit_label": label, "fit_reasons": reasons}


def _as_before_fix(tx, table, fit):
    # What 6a81f12b stored for "Posted Yesterday": a Fresh 1d signal; R2 carries a non-public score.
    for ext, (score, label, reasons) in (("R1", fit.values()), ("R2", (42, "CHECK", "Custom"))):
        tx(f"UPDATE {table} SET days_open=1, freshness_tier='FRESH', ghost_reason='', age_floor_since='',"
           " fit_score=?, fit_label=?, fit_reasons=? WHERE external_job_id=?", [score, label, reasons, ext])
        if table == "jobs":
            tx("UPDATE jobs SET age_days=1 WHERE external_job_id=?", [ext])

def test_upgraded_public_rows_follow_the_repaired_date_signal_without_a_crawl(empty_db, live_env, monkeypatch, tmp_path):
    from jobos.db import init_db

    empty_db.migrate()
    live.initialize_public_index([BOARD])
    earlier = REF_NOW - timedelta(hours=146.9)
    _crawl(empty_db, monkeypatch, earlier, {1: "Posted Today", 2: "Posted Today"})
    _crawl(empty_db, monkeypatch, REF_NOW, {1: "Posted Yesterday", 2: "Posted Yesterday"})
    ingested = _rows()["R1"]
    fixed = {k: ingested[k] for k in ("fit_score", "fit_label", "fit_reasons")}
    assert fixed == _public_fit(ingested, 6, "ACTIVE") and "Fresh" not in fixed["fit_reasons"]
    stale = _public_fit(ingested, 1, "FRESH")
    assert stale["fit_score"] > fixed["fit_score"] and "Fresh 1d" in stale["fit_reasons"]
    with closing(get_conn()) as conn, conn:
        _as_before_fix(conn.execute, "jobs", stale)
    with empty_db.tx() as tx:
        _as_before_fix(tx.run, "job_observations", stale)
    init_db()  # Upgrade of the warm local cache: no crawl.
    rows = _rows()
    assert {k: rows["R1"][k] for k in fixed} == fixed and (rows["R1"]["days_open"], rows["R1"]["freshness_tier"]) == (6, "ACTIVE")
    assert (rows["R2"]["fit_score"], rows["R2"]["fit_reasons"], rows["R2"]["days_open"]) == (42, "Custom", 6)
    # Restore from the history written before the fix into a cold cache.
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "restored.db"))
    live.initialize_public_index([BOARD])
    assert history.hydrate_sqlite_from_history(empty_db, now=REF_NOW + timedelta(days=2)) == 2 * 86400
    rows = _rows()
    assert {k: rows["R1"][k] for k in fixed} == fixed and rows["R1"]["age_floor_since"] == history._stamp(earlier)
    assert (rows["R2"]["fit_score"], rows["R2"]["fit_reasons"]) == (42, "Custom")
    with TestClient(app) as client:
        item = next(j for j in client.get("/api/jobs", params={"company": BOARD["name"]}).json()["items"]
                    if j["url"].endswith("Engineer_R1"))
    assert (item["days_open"], item["freshness_tier"], item["age_clamped"]) == (6, "ACTIVE", True)
    assert (item["fit_score"], item["fit_label"], item["fit_reasons"]) == tuple(fixed.values())


def test_history_older_first_sighting_rescores_the_local_public_row(empty_db, live_env, monkeypatch, tmp_path):
    empty_db.migrate()
    live.initialize_public_index([BOARD])
    earlier = REF_NOW - timedelta(hours=116.4)
    _crawl(empty_db, monkeypatch, earlier, {1: "Posted Today"})
    # A cold local cache first meets the ID now; only history knows the earlier sighting.
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "cold.db"))
    live.initialize_public_index([BOARD])
    _crawl(empty_db, monkeypatch, REF_NOW, {1: "Posted Yesterday"})
    row = _rows()["R1"]
    assert (row["days_open"], row["freshness_tier"], row["age_floor_since"]) == (4, "ACTIVE", history._stamp(earlier))
    assert {k: row[k] for k in ("fit_score", "fit_label", "fit_reasons")} == _public_fit(row, 4, "ACTIVE")
    with empty_db.read_tx() as tx:
        durable = tx.one("SELECT fit_score, fit_label, fit_reasons FROM job_observations WHERE external_job_id='R1'")
    assert durable == _public_fit(row, 4, "ACTIVE")
