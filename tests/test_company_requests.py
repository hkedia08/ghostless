import asyncio
import json
import socket
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from jobos import company_requests as requests
from jobos import history, http_policy, scout_ai
from jobos.server import app
from storage_fixtures import empty_db as empty_db, live_env as live_env

URL = "/api/company-requests"
HEADERS = {"Origin": "https://testserver", "User-Agent": "Mozilla/5.0"}


def test_request_origin_body_throttle_and_no_pasted_urls(live_env, monkeypatch):
    monkeypatch.setattr(requests, "safe_pinned_request", lambda *_: pytest.fail("unexpected HTTP"))
    with TestClient(app) as client:
        body = {"query": "Stripe"}
        assert client.post(URL, json=body).status_code == 403
        assert client.post(URL, json=body, headers={"Origin": "https://untrusted.example"}).status_code == 403
        assert client.post(URL, json={"query": "x" * 65537}, headers=HEADERS).status_code == 413
        for query in ("http://localhost/", "https://169.254.169.254/", "https://[::1]/", "https://user@jobs.example.org/",
                      "https://careers.example.org:8443/"):
            assert client.post(URL, json={"query": query}, headers=HEADERS).status_code == 422
        assert client.post(URL, json=body, headers=HEADERS).status_code == 429
    with TestClient(app, headers=HEADERS) as client:
        for query in ("Stripe", "https://job-boards.greenhouse.io/stripe"):
            response = client.post(URL, json={"query": query})
            assert response.headers["cache-control"] == "no-store"
            assert response.json()["company_url"] == "/companies/stripe"
        direct = client.post(URL, json={"query": "https://boards.greenhouse.io/stripe/jobs/429?tracking=private"})
        assert direct.json()["check_path"] == "/check/greenhouse/stripe/429"
        assert client.post(URL, json={"query": "https://example.wd5.myworkdayjobs.com/jobs"}).json()["status"] == "workday_detected"


def test_pinned_https_rejects_private_mixed_dns_redirect_and_oversized(monkeypatch):
    endpoint = "https://api.lever.co/v0/postings/sample?mode=json"
    addresses = ["8.8.8.8"]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (socket.AF_INET6 if ":" in ip else socket.AF_INET, 1, 6, "", (ip, 443)) for ip in addresses])
    seen = []
    responses = [httpx.Response(302, headers={"location": "https://other.example/"}),
                 httpx.Response(200, content=b"x" * (http_policy.MAX_PROBE_BYTES + 1)),
                 httpx.Response(200, content=b"[]")]

    def handle(req):
        seen.append(req)
        return responses.pop(0)

    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: factory(transport=httpx.MockTransport(handle), **kwargs))
    for ip in ("127.0.0.1", "169.254.169.254", "10.0.0.1", "::1", "::ffff:192.168.0.1", "fe80::1", "100.64.0.1"):
        addresses.append(ip)
        with pytest.raises(scout_ai.PlannerError):
            asyncio.run(http_policy.safe_pinned_request(endpoint))
        addresses.pop()
    assert not seen
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(http_policy.safe_pinned_request(endpoint))
    with pytest.raises(ValueError):
        asyncio.run(http_policy.safe_pinned_request(endpoint))
    assert asyncio.run(http_policy.safe_pinned_request(endpoint)) == b"[]"
    assert len(seen) == 3
    for req in seen:
        assert req.url.host == "8.8.8.8" and req.headers["Host"] == req.extensions["sni_hostname"] == "api.lever.co"


def test_votes_preview_cache_and_manual_export(live_env, empty_db, monkeypatch):
    empty_db.migrate()
    calls = []

    async def probe(url):
        calls.append(url)
        return json.dumps({"jobs": [
            {"title": f"Engineer {i}", "id": i, "absolute_url": f"https://job-boards.greenhouse.io/sample/jobs/{i}",
             "first_published": (datetime.now(UTC)-timedelta(days=i)).isoformat()}
            for i in range(8, 0, -1)]}).encode()

    monkeypatch.setattr(requests, "safe_pinned_request", probe)
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    token = "test-only-requests-key-not-a-secret"
    monkeypatch.setenv("GHOSTLESS_ADMIN_TOKEN", token)
    with TestClient(app, headers={**HEADERS, "X-Forwarded-For": "192.0.2.1"}) as client:
        monkeypatch.setattr(history, "_db", empty_db)
        submitted = {"query": "https://job-boards.greenhouse.io/sample?source=private"}
        first = client.post(URL, json=submitted).json()
        assert first["status"] == "found" and first["vote_count"] == 1
        assert [item["check_path"] for item in first["live_preview"]] == [f"/check/greenhouse/sample/{i}" for i in range(1, 6)]
        assert client.post(URL, json={"query": "Sample"}).json()["vote_count"] == 1
        assert client.post(URL, json=submitted, headers={"X-Forwarded-For": "192.0.2.2"}).json()["vote_count"] == 2
        assert calls == ["https://boards-api.greenhouse.io/v1/boards/sample/jobs?content=false"]
        [board] = requests.ranked_requests(empty_db, 10, export=True)["boards"]
        assert board["url"] == calls[0] and board["slug"] == "sample"
        report = client.get("/api/admin/company-requests", headers={"Authorization": "Bearer " + token})
        assert report.json()["items"][0]["votes"] == 2 and "private" not in report.text
        with empty_db.read_tx() as tx:
            assert "private" not in str(tx.all("SELECT * FROM company_requests"))
        monkeypatch.setattr(requests, "MAX_COMPANY_REQUESTS", 1)
        assert client.post(URL, json={"query": "Another Example"}).status_code == 429
        assert len(calls) == 1


def test_careers_input_probes_only_constructed_official_endpoints(live_env, monkeypatch):
    calls = []

    async def probe(url):
        calls.append(url)
        return b"[]" if "lever.co" in url else b'{"jobs":[],"content":[]}'

    monkeypatch.setattr(requests, "safe_pinned_request", probe)
    with TestClient(app, headers=HEADERS) as client:
        result = client.post(URL, json={"query": "https://careers.sample.test/jobs?token=private"})
        assert result.json()["status"] == "not_found"
        assert {httpx.URL(u).host for u in calls} == http_policy.ALLOWED_ATS_HOSTS
        assert not any("sample.test" in u or "private" in u for u in calls)
