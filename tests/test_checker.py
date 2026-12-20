"""Job receipts only contact deterministic API URLs through a local mock transport."""

import struct
from datetime import UTC, datetime, timedelta

import httpx
import pytest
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
    with TestClient(app) as tc:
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
    assert client.get("/check").text.count("data-example=") == 3
    for url, tier in (("https://stripe.com/jobs/list?gh_jid=123&private=marker", "GHOST"),
                      (f"https://jobs.ashbyhq.com/demo/{ID}", "AGING"), (f"https://jobs.ashbyhq.com/demo/{OTHER}", "AGING"),
                      (f"https://jobs.lever.co/demo/{ID}", "FRESH"), ("https://jobs.smartrecruiters.com/Acme/555", "AGING")):
        res = client.post("/api/check-url", json={"url": url})
        assert res.status_code == 200 and res.json()["tier"] == tier
        path = res.json()["path"]
        assert path.startswith("/check/") and "private" not in path
        html = client.get(path)
        assert html.status_code == 200 and "max-age=1800" in html.headers["cache-control"]
        assert f'property="og:image" content="https://jobs.example.test{path}/card.png"' in html.text
        assert "Share on X" in html.text and "Alert me free" in html.text and "<script>demo" not in html.text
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
