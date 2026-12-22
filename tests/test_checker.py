"""Job receipts only contact deterministic API URLs through a local mock transport."""

import struct
from unittest.mock import Mock
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from jobos import checker, seo
from jobos.live_index import _persist_batch_results, load_public_catalog
from jobos.server import app

ID = "12345678-1234-1234-1234-123456789abc"
OTHER = "12345678-1234-1234-1234-123456789def"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "jobs.db"))
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("SAAS_ENABLED", "0")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://jobs.example.test")
    checker._cache.clear()
    with TestClient(app, headers={"Origin": "https://jobs.example.test"}) as tc:
        yield tc
    checker._cache.clear()


@pytest.mark.parametrize("url,expected", [
    ("https://boards.greenhouse.io/demo/jobs/123?source=a", ("greenhouse", "demo", "123")),
    ("https://job-boards.greenhouse.io/demo/jobs/123/", ("greenhouse", "demo", "123")),
    ("https://stripe.com/jobs/listing/engineer?gh_jid=123", ("greenhouse", "stripe", "123")),
    (f"https://jobs.lever.co/demo/{ID}", ("lever", "demo", ID)),
    (f"https://jobs.ashbyhq.com/demo/{ID}?utm_source=board", ("ashby", "demo", ID)),
    ("https://jobs.smartrecruiters.com/Acme/555-junior-engineer", ("smartrecruiters", "Acme", "555")),
])
def test_supported_links(url, expected):
    assert checker.parse_job_url(url) == expected


def test_live_examples_and_check_link_handoff(client, monkeypatch):
    from html import unescape

    from test_seo import PageMetadata

    board = next(b for b in load_public_catalog() if b["name"] == "Stripe")
    now = datetime.now(UTC)
    roles = []
    for i, days in enumerate([1] * 55 + [32, 103]):
        stamp = (now - timedelta(days=days)).isoformat()
        roles.append({"title": f"Software Engineer {i}", "location": "Noida",
                      "first_published_at": stamp, "updated_at": now.isoformat() if days == 32 else stamp,
                      "url": f"https://boards.greenhouse.io/stripe/jobs/{i}"})
    _persist_batch_results([(board, roles, True)])
    seo.rebuild_seo_snapshot()
    page = client.get("/check")
    links = {attrs["data-example"]: attrs["href"] for tag, attrs in PageMetadata(page.text).tags if "data-example" in attrs}
    assert len(links) == 3 and "your-board" not in page.text
    assert links["Refreshed ≤45d"] == "/check/greenhouse/stripe/55"
    assert links["Long-open >90d"] == "/check/greenhouse/stripe/56"
    assert int(links["Fresh ≤3d"].split("/")[-1]) < 55
    monkeypatch.setattr(checker, "_fetch", lambda url: {"id": 56, "title": "Software Engineer", "first_published": stamp})
    res = client.get("/check", params={"url": roles[-1]["url"] + "?ref=private"}, follow_redirects=False)
    assert res.status_code == 302 and res.headers["location"] == links["Long-open >90d"]
    assert "Open 103 days" in client.get(res.headers["location"]).text
    for link in ("https://www.linkedin.com/jobs/view/1", "https://careers.example.test/"):
        prompt = unescape(client.get("/check", params={"url": link}).text)
        assert "click Apply" in prompt and 'href="/companies"' in prompt and link not in prompt


def test_greenhouse_custom_domain_requires_a_matching_indexed_board(client):
    board = next(b for b in load_public_catalog() if b["name"] == "Stripe")
    url = "https://hiring.example.test/posting?gh_jid=550"
    _persist_batch_results([(board, [{"title": "Software Engineer", "url": url, "location": "London"}], True)])
    seo.rebuild_seo_snapshot()
    assert checker.parse_job_url(url + "&ref=somewhere") == ("greenhouse", "stripe", "550")
    with pytest.raises(ValueError):
        checker.parse_job_url(url + "1")


def test_other_urls_and_noncanonical_identifiers_never_reach_network(client, monkeypatch):
    monkeypatch.setattr(checker, "_fetch", lambda *_: pytest.fail("unexpected API request"))
    for link in ("https://localhost/?gh_jid=100", "https://stripe.com.attacker.test/?gh_jid=1",
                 "https://boards.greenhouse.io.evil.test/x/jobs/1", "https://user@boards.greenhouse.io/x/jobs/1",
                 "https://boards.greenhouse.io/../jobs/1", "https://boards.greenhouse.io/%2F/jobs/1",
                 "https://boards.greenhouse.io:443/x/jobs/1", "https://jobs.lever.co/a/abc",
                 "http://boards.greenhouse.io/x/jobs/1", "https://jobs.ashbyhq.com/test/1",
                 "https://jobs.smartrecruiters.com/a/123/extra"):
        assert client.post("/api/check-url", json={"url": link}).status_code == 422
    for path in ("bad/test/123", "greenhouse/demo/1x", "greenhouse/%2E%2E/123", "lever/demo/1"):
        assert client.get("/check/" + path).status_code == 404


def test_ats_lookup_receipt_metadata_and_cache(client, monkeypatch):
    calls = []
    now = datetime.now(UTC)
    date = (now - timedelta(days=30)).isoformat()
    payloads = {
        "boards-api.greenhouse.io": {"id": 123, "title": "Engineer <script>demo</script>",
                                     "first_published": date, "updated_at": now.isoformat()},
        "api.lever.co": {"id": ID, "text": "Developer", "createdAt": int(now.timestamp() * 1000)},
        "api.ashbyhq.com": {"jobs": [{"id": key, "title": "Developer", "publishedAt": date} for key in (ID, OTHER)]},
        "api.smartrecruiters.com": {"id": "555", "name": "Developer", "releasedDate": date},
    }

    def handler(req):
        calls.append(str(req.url))
        return httpx.Response(200, json=payloads[req.url.host])

    original = httpx.Client
    monkeypatch.setattr(checker.httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    assert "Live examples will appear" in client.get("/check").text
    for url, tier in (("https://stripe.com/jobs/list?gh_jid=123&private=marker", "GHOST"),
                      (f"https://jobs.ashbyhq.com/demo/{ID}", "AGING"), (f"https://jobs.ashbyhq.com/demo/{OTHER}", "AGING"),
                      (f"https://jobs.lever.co/demo/{ID}", "FRESH"), ("https://jobs.smartrecruiters.com/Acme/555", "AGING")):
        res = client.post("/api/check-url", json={"url": url})
        assert res.status_code == 200 and res.json()["tier"] == tier
        path = res.json()["path"]
        assert path.startswith("/check/") and "private" not in path
        html = client.get(path)
        assert html.status_code == 200 and html.headers["cache-control"] == "private, no-cache"
        assert f'property="og:image" content="https://jobs.example.test{path}/card.png"' in html.text
        assert "Share on X" in html.text and "Alert me free" in html.text and "<script>demo" not in html.text
        trusted = {
            "greenhouse": "https://job-boards.greenhouse.io/stripe/jobs/123",
            "lever": f"https://jobs.lever.co/demo/{ID}",
            "ashby": f"https://jobs.ashbyhq.com/demo/{res.json()['job_id']}",
            "smartrecruiters": "https://jobs.smartrecruiters.com/Acme/555",
        }[res.json()["ats"]]
        assert f'href="{trusted}" target="_blank" rel="noopener noreferrer nofollow"' in html.text
        assert "Open Official Listing" in html.text
        if tier == "GHOST":
            assert "Refreshed +30d after publish" in html.text
        png = client.get(path + "/card.png")
        assert png.content.startswith(b"\x89PNG\r\n\x1a\n") and struct.unpack(">II", png.content[16:24]) == (1200, 630)
    assert calls == [
        "https://boards-api.greenhouse.io/v1/boards/stripe/jobs/123",
        "https://api.ashbyhq.com/posting-api/job-board/demo",
        f"https://api.lever.co/v0/postings/demo/{ID}",
        "https://api.smartrecruiters.com/v1/companies/Acme/postings/555",
    ]


def test_canonical_cache_retries_errors_and_expires_after_ten_minutes(client, monkeypatch):
    clock = Mock()
    clock.monotonic.return_value = 100
    monkeypatch.setattr(checker, "time", clock)
    listing = {"id": 34, "title": "Backend Engineer"}
    fetch = Mock(side_effect=[HTTPException(503, "Unavailable"), listing, HTTPException(404, "Missing"), listing])
    monkeypatch.setattr(checker, "_fetch", fetch)
    link = {"url": "https://boards.greenhouse.io/Stripe/jobs/34?tracking=ignored"}
    canonical = {"url": "https://job-boards.greenhouse.io/stripe/jobs/34"}
    assert client.post("/api/check-url", json=link).status_code == 503
    assert client.post("/api/check-url", json=link).status_code == 200
    clock.monotonic.return_value = 699
    assert client.post("/api/check-url", json=canonical).status_code == 200
    assert fetch.call_count == 2
    clock.monotonic.return_value = 700
    assert client.post("/api/check-url", json=canonical).status_code == 404
    assert client.post("/api/check-url", json=canonical).status_code == 200
    assert fetch.call_count == 4


def test_oversized_missing_and_rate_limited_checks(client, monkeypatch):
    original = httpx.Client
    monkeypatch.setattr(checker, "MAX_BOARD_BYTES", 10)
    responses = iter([httpx.Response(200, content=b"x" * 11), httpx.Response(404),
                      httpx.Response(302, headers={"location": "https://example.test/"})])
    transport = httpx.MockTransport(lambda req: next(responses))
    monkeypatch.setattr(checker.httpx, "Client", lambda **kw: original(transport=transport, **kw))
    link = {"url": "https://boards.greenhouse.io/demo/jobs/123"}
    for status in (502, 404, 502):
        assert client.post("/api/check-url", json=link).status_code == status
    for _ in range(17):
        assert client.post("/api/check-url", json={"url": "not a job link"}).status_code == 422
    assert client.post("/api/check-url", json=link).status_code == 429


def test_receipt_distinguishes_missing_and_unverified_before_a_matching_listing(client, monkeypatch):
    from test_seo import PageMetadata

    replies = iter([httpx.Response(410), httpx.Response(429), httpx.Response(403),
                    httpx.Response(200, json={"title": "Careers"}),
                    httpx.Response(200, json={"id": 124, "title": "Other role"}),
                    httpx.Response(200, json={"id": 123, "title": "Right role"})])

    def reply(request):
        assert str(request.url) == "https://boards-api.greenhouse.io/v1/boards/stripe/jobs/123"
        return next(replies)

    original = httpx.Client
    monkeypatch.setattr(checker.httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(reply), **kw))
    path = "/check/greenhouse/stripe/123"
    careers = next(b["career_url"] for b in load_public_catalog() if b["name"] == "Stripe")
    for status in (404, 502, 502, 502, 502):
        response = client.get(path)
        assert response.status_code == status and response.headers["cache-control"] == "no-store"
        headline = "Listing not returned" if status == 404 else "Could not verify this link"
        assert headline in PageMetadata(response.text).title
        assert f'href="{careers}"' in response.text and "Job ID: 123" in response.text
        assert "Open Official Listing" not in response.text and "Other role" not in response.text
    found = client.get(path)
    assert found.status_code == 200 and "Right role" in found.text
    assert 'href="https://job-boards.greenhouse.io/stripe/jobs/123"' in found.text
