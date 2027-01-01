"""Focused unit tests for Ghostless Chrome Extension API (ext_api.py)."""

from __future__ import annotations

import json
import weakref
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from jobos import checker, ext_api, live_index, seo
from jobos.server import app
from storage_fixtures import live_env as live_env

ALLOWED_EXT_ORIGIN = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"
OTHER_EXT_ORIGIN = "chrome-extension://pppppppppppppppppppppppppppppppp"
MOZ_ORIGIN = "moz-extension://123e4567-e89b-12d3-a456-426614174000"


@pytest.fixture
def client(live_env, monkeypatch):
    monkeypatch.setenv("GHOSTLESS_EXT_ORIGINS", f"{ALLOWED_EXT_ORIGIN},{MOZ_ORIGIN}")
    monkeypatch.setattr(checker, "_fetch", lambda *_: pytest.fail("unexpected network access"))
    checker._cache.clear()
    now = datetime.now(UTC)

    def role(company, ident, title, location, days, gap=0):
        posted = now - timedelta(days=days)
        return dict(
            title=title,
            location=location,
            first_published_at=posted.isoformat(),
            updated_at=(posted + timedelta(days=gap)).isoformat(),
            external_job_id=ident,
            url=f"https://boards.greenhouse.io/{company}/jobs/{ident}",
        )

    boards = {b["name"]: b for b in live_index.load_public_catalog()}
    with TestClient(app) as tc:
        live_index._persist_batch_results(
            [
                (
                    boards["Stripe"],
                    [
                        role("stripe", "6123456", "Senior Backend Engineer, Payments", "Bengaluru, India", 1),
                        role("stripe", "6123999", "Senior Backend Engineer, Payments", "Dublin, Ireland", 26),
                    ],
                    True,
                ),
                (
                    boards["Cloudflare"],
                    [role("cloudflare", "5901122", "Systems Engineer, Rust", "Remote, US", 50, 37)],
                    True,
                ),
            ]
        )
        seo.rebuild_seo_snapshot()
        yield tc
    checker._cache.clear()


def test_batch_lookup_four_tier_waterfall(client: TestClient):
    payload = {
        "surface": "linkedin",
        "items": [
            # Tier 1: Exact ATS URL
            {
                "client_id": "c_exact",
                "url": "https://boards.greenhouse.io/stripe/jobs/6123456?utm_source=li",
                "company": "Stripe",
                "title": "Ignored because URL matches",
            },
            # Tier 2: Company suffix strip + exact normalized title + location tie-breaker (Dublin vs Bengaluru)
            {
                "client_id": "c_high",
                "company": "Stripe, Inc.",
                "title": "Senior Backend Engineer, Payments",
                "location": "Dublin, Ireland",
            },
            # Tier 3: Fuzzy Jaccard >= 0.75 with parenthetical suffix stripped
            {
                "client_id": "c_fuzzy",
                "company": "Cloudflare Technologies LLC",
                "title": "Systems Engineer - Rust (Remote)",
                "location": "Remote, US",
            },
            # Tier 3 role-level conflict guard: Senior vs Intern must NOT fuzzy match -> falls back to company_only
            {
                "client_id": "c_conflict",
                "company": "Stripe",
                "title": "Intern Backend Engineer, Payments",
            },
            # Tier 4: Company alias match only
            {
                "client_id": "c_company",
                "company": "Stripe Inc.",
                "title": "Corporate Legal Counsel",
            },
            # Unmatched employer
            {
                "client_id": "c_none",
                "company": "Acme Local Bakery LLC",
                "title": "Operations Manager",
            },
        ],
    }

    resp = client.post(
        "/api/ext/lookup",
        json=payload,
        headers={"Origin": ALLOWED_EXT_ORIGIN},
    )
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == ALLOWED_EXT_ORIGIN
    assert resp.headers["access-control-allow-credentials"] == "false"
    assert resp.headers["vary"] == "Origin"
    assert resp.headers["cache-control"] == "private, no-store"

    by_id = {r["client_id"]: r for r in resp.json()["results"]}

    assert by_id["c_exact"]["match_confidence"] == "exact"
    assert by_id["c_exact"]["job"]["job_id"] == "6123456"
    assert by_id["c_exact"]["job"]["tier"] == "FRESH"
    assert by_id["c_exact"]["company_index"]["health_grade"] == seo.get_seo_snapshot().companies["stripe"].health_grade

    assert by_id["c_high"]["match_confidence"] == "high"
    assert by_id["c_high"]["job"]["job_id"] == "6123999"  # Dublin tie-breaker won over Bengaluru
    assert by_id["c_high"]["job"]["tier"] == "AGING"

    assert by_id["c_fuzzy"]["match_confidence"] == "medium"
    assert by_id["c_fuzzy"]["job"]["job_id"] == "5901122"
    assert by_id["c_fuzzy"]["job"]["badge_label"] == "REFRESHED · +37d"

    assert by_id["c_conflict"]["match_confidence"] == "company_only"
    assert by_id["c_conflict"]["job"] is None
    assert by_id["c_conflict"]["company_index"]["slug"] == "stripe"

    assert by_id["c_company"]["match_confidence"] == "company_only"
    assert by_id["c_company"]["job"] is None

    assert by_id["c_none"]["match_confidence"] == "none"
    assert by_id["c_none"]["job"] is None
    assert by_id["c_none"]["company_index"] is None


def test_skipped_board_and_careers_only_employer_do_not_offer_fresh_receipts(client, monkeypatch):
    monkeypatch.setattr(checker, "lookup", lambda *_: pytest.fail("unexpected live check"))
    stripe = next(b for b in live_index.load_public_catalog() if b["name"] == "Stripe")
    live_index._persist_batch_results([({**stripe, "_skipped": True}, [], False)])
    seo.rebuild_seo_snapshot()
    response = client.post("/api/ext/lookup", headers={"Origin": ALLOWED_EXT_ORIGIN},
                           json={"surface": "ats", "items": [
                               {"client_id": "a", "url": "https://boards.greenhouse.io/stripe/jobs/6123456"},
                               {"client_id": "b", "url": "https://boards.greenhouse.io/coursera/jobs/42"}]})
    older, link = response.json()["results"]
    assert older["job"]["badge_label"] == "UNCONFIRMED" and not older["job"]["receipt_url"]
    assert older["company_index"]["check_status"] == "skipped" and not older["company_index"]["health_grade"]
    assert link["company_index"]["grade_limit"] == "Careers link only"
    assert not link["needs_live_check"] and not link["ats_target"] and not link["job"]


def test_batch_lookup_never_calls_live_checker_on_unindexed_ats_url(client, monkeypatch):
    monkeypatch.setattr(checker, "lookup", lambda *_: pytest.fail("unexpected live check"))
    monkeypatch.setattr(seo, "get_conn", lambda: pytest.fail("unexpected SQL read"))
    url = "https://jobs.lever.co/newco/123e4567-e89b-12d3-a456-426614174000"
    response = client.post(
        "/api/ext/lookup",
        headers={"Origin": MOZ_ORIGIN},
        json={"surface": "ats", "items": [{"client_id": "one", "url": url}]},
    )
    assert response.headers["access-control-allow-origin"] == MOZ_ORIGIN
    [item] = response.json()["results"]
    assert item["needs_live_check"] and item["ats_target"]["slug"] == "newco"


def test_fuzzy_threshold_and_role_conflicts(client):
    snap = seo.get_seo_snapshot()
    for title, confidence in (
        ("Backend Engineer Payments", "medium"),
        ("Senior Software Backend Engineer Payments", "medium"),
        ("Senior Software Backend Engineer Payments Python", "company_only"),
    ):
        item = ext_api.LookupItem(client_id="job", company="Stripe", title=title)
        assert snap.ext_index.match_item(item, snap)["match_confidence"] == confidence
    group = ext_api._TitleGroup()
    job = next(iter(snap.ext_index.ids.values()))
    common = "backend engineer payments cloud services python platform"
    tokens = ext_api.tokenize("senior " + common)
    original = weakref.ref(tokens)
    group.add(tokens, job)
    del tokens
    assert original() is None
    assert group.best(ext_api.tokenize(common), 8) == (7 / 8, job)
    assert group.best(ext_api.tokenize("senior lead " + common), 8) == (8 / 9, job)
    assert group.best(ext_api.tokenize("intern " + common), 8)[1] is None


def test_cors_isolation_blocks_unlisted_and_web_origins(client: TestClient):
    body = {"surface": "linkedin", "items": [{"client_id": "c_0", "company": "Stripe", "title": "SWE"}]}

    # Missing Origin -> 403
    assert client.post("/api/ext/lookup", json=body).status_code == 403
    # Arbitrary web origin -> 403
    r_web = client.post("/api/ext/lookup", json=body, headers={"Origin": "https://evil.example"})
    assert r_web.status_code == 403
    assert "access-control-allow-origin" not in r_web.headers
    # Different unlisted chrome-extension ID -> 403
    assert client.post("/api/ext/lookup", json=body, headers={"Origin": OTHER_EXT_ORIGIN}).status_code == 403

    # Allowed preflight OPTIONS -> 204 with Credentials: false
    opt_ok = client.options("/api/ext/lookup", headers={"Origin": ALLOWED_EXT_ORIGIN})
    assert opt_ok.status_code == 204
    assert opt_ok.headers["access-control-allow-origin"] == ALLOWED_EXT_ORIGIN
    assert opt_ok.headers["access-control-allow-credentials"] == "false"

    # Disallowed preflight OPTIONS -> 403
    assert client.options("/api/ext/lookup", headers={"Origin": "https://evil.example"}).status_code == 403
    for origin in (ALLOWED_EXT_ORIGIN, MOZ_ORIGIN):
        response = client.post("/api/check-url", headers={"Origin": origin}, json={"url": "https://example.test"})
        assert response.status_code == 403 and "access-control-allow-origin" not in response.headers
        assert "access-control-allow-origin" not in client.get("/api/account", headers={"Origin": origin}).headers


def test_strict_16kib_body_cap_and_batch_limits(client: TestClient):
    # > 16 KiB raw payload -> 413 BEFORE JSON validation
    oversized = json.dumps(
        {
            "surface": "linkedin",
            "items": [{"client_id": f"c_{i}", "company": "A" * 100, "title": "B" * 180} for i in range(60)],
        }
    )
    assert len(oversized.encode("utf-8")) > ext_api.MAX_EXT_BODY_BYTES
    r_413 = client.post(
        "/api/ext/lookup",
        content=oversized,
        headers={"Origin": ALLOWED_EXT_ORIGIN, "Content-Type": "application/json"},
    )
    assert r_413.status_code == 413

    # > 25 items within 16 KiB -> 422
    too_many = {
        "surface": "linkedin",
        "items": [{"client_id": f"c_{i}", "company": "Stripe", "title": "SWE"} for i in range(26)],
    }
    r_26 = client.post("/api/ext/lookup", json=too_many, headers={"Origin": ALLOWED_EXT_ORIGIN})
    assert r_26.status_code == 422

    # Control characters rejected -> 422
    bad_ctrl = {
        "surface": "linkedin",
        "items": [{"client_id": "c_0", "company": "Stripe\x00", "title": "SWE"}],
    }
    assert client.post("/api/ext/lookup", json=bad_ctrl, headers={"Origin": ALLOWED_EXT_ORIGIN}).status_code == 422


def test_ext_check_index_hit_edge_caching_and_invalid_ats_rejection(client: TestClient):
    # Index hit returns s-maxage=900, ETag, and 304 on matching If-None-Match
    r = client.get(
        "/api/ext/check/greenhouse/stripe/6123456",
        headers={"Origin": ALLOWED_EXT_ORIGIN},
    )
    assert r.status_code == 200
    assert "s-maxage=900" in r.headers["cache-control"]
    assert r.headers["access-control-allow-credentials"] == "false"
    etag = r.headers["etag"]
    assert r.json()["job"]["title"] == "Senior Backend Engineer, Payments"

    r_304 = client.get(
        "/api/ext/check/greenhouse/stripe/6123456",
        headers={"Origin": ALLOWED_EXT_ORIGIN, "If-None-Match": etag},
    )
    assert r_304.status_code == 304
    private = client.get("/api/ext/check/greenhouse/stripe/6123456", headers={"Cookie": "x=1"})
    assert private.headers["cache-control"] == "private, no-store"
    for path in ("workday/acme/12345", "greenhouse/stripe/bad", "ashby/newco/not-a-uuid", "evil/169.254.169.254/123"):
        response = client.get("/api/ext/check/" + path)
        assert response.status_code == 404 and response.headers["cache-control"] == "no-store"


def test_live_fallback_errors_and_rate_limits(client, monkeypatch):
    path = "/api/ext/check/greenhouse/newco/999999"
    fetch = Mock(side_effect=[HTTPException(503, "Offline"), {"title": "Engineer", "id": "999999"}])
    monkeypatch.setattr(checker, "_fetch", fetch)
    error = client.get(path, headers={"Origin": ALLOWED_EXT_ORIGIN})
    assert error.status_code == 503 and error.headers["cache-control"] == "no-store"
    assert error.headers["access-control-allow-origin"] == ALLOWED_EXT_ORIGIN
    for _ in range(14):
        response = client.get(path)
        assert response.json()["job"]["title"] == "Engineer"
        assert response.headers["cache-control"] == ext_api.CHECK_CACHE
    assert fetch.call_count == 2
    blocked = client.get(path)
    assert blocked.status_code == 429 and blocked.headers["cache-control"] == "no-store"
    assert "retry-after" in blocked.headers


def test_batch_rate_limit_and_chunked_cap(client, monkeypatch):
    headers = {"Origin": ALLOWED_EXT_ORIGIN}
    monkeypatch.setattr(ext_api, "BATCH_RATE_LIMIT_PER_MIN", 2)
    path = "/api/ext/lookup"
    assert client.post(path, headers=headers, content=iter([b" " * 8192, b" " * 8193])).status_code == 413
    body = {"surface": "indeed", "items": [{"client_id": str(i), "company": "Stripe"} for i in range(25)]}
    assert len(client.post(path, headers=headers, json=body).json()["results"]) == 25
    assert client.post(path, headers=headers, json=body).status_code == 429


def test_rotating_addresses_are_bounded_and_expired(monkeypatch):
    clock = Mock()
    clock.monotonic.return_value = 100
    monkeypatch.setattr(ext_api, "time", clock)
    limiter = ext_api.SlidingWindowLimiter(max_keys=3)
    for suffix in (1, 2, 3, 1, 4):
        limiter.check("lookup", f"2001:db8::{suffix}", 2)
    assert list(limiter._events) == [("lookup", f"2001:db8::{n}") for n in (3, 1, 4)]
    with pytest.raises(HTTPException) as error:
        limiter.check("lookup", "2001:db8::1", 2)
    assert error.value.status_code == 429
    clock.monotonic.return_value = 160
    limiter.check("check", "2001:db8::5", 2)
    assert list(limiter._events) == [("check", "2001:db8::5")]


def test_cold_index_never_fetches_or_caches(live_env, monkeypatch):
    monkeypatch.setattr(checker, "lookup", lambda *_: pytest.fail("cold request contacted checker"))
    monkeypatch.delenv("GHOSTLESS_EXT_ORIGINS", raising=False)
    with TestClient(app) as client:
        response = client.get("/api/ext/check/greenhouse/stripe/123", headers={"Origin": ALLOWED_EXT_ORIGIN})
        assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
        assert "etag" not in response.headers
        assert client.get("/privacy").text.count('id="chrome-extension"') == 1
