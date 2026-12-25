"""Local regression contracts for public request boundaries and output handling."""

import asyncio
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import openpyxl
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

import test_accounts as accounts
import test_commerce as commerce_tests
from jobos import applier, bootstrap, checker, live_index, scanner, scout_ai, seo
from jobos.http_policy import client_ip
from jobos.saas import alerts, email, storage
from jobos.saas.data import token_hash
from jobos.saas.routes import RUNTIME
from jobos.server import _cached_jobs, app
from test_seo import PageMetadata

provider, env, server = accounts.provider, accounts.env, accounts.server
empty_db, db, commerce = accounts.empty_db, accounts.db, commerce_tests.commerce
ORIGIN = accounts.ORIGIN
HEADERS = {"Origin": ORIGIN, "User-Agent": "Mozilla/5.0"}
SUBSCRIBE = "/api/alerts/subscribe"
ALERT = {"email": "reader@example.test", "scope_type": "query", "scope_value": "python"}


def test_cold_index_is_not_cached_before_or_during_first_crawl(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "cold.db"))
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("SAAS_ENABLED", "0")
    paths = ("/api/jobs", "/api/companies", "/api/ghost-index", "/api/feed.xml")
    with TestClient(app) as client:
        for running, state in ((False, "unavailable"), (True, "indexing")):
            monkeypatch.setitem(live_index.LIVE_INDEX_STATE, "running", running)
            for path in paths:
                response = client.get(path, headers={"If-None-Match": "*"})
                assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
                assert "etag" not in response.headers
                if path == "/api/jobs":
                    assert response.json()["index_state"] == state
            assert _cached_jobs.cache_info().currsize == 0
        monkeypatch.setitem(live_index.LIVE_INDEX_STATE, "running", False)
        board = next(b for b in live_index.load_public_catalog() if b["name"] == "Stripe")
        live_index._persist_batch_results([(board, [{"title": "Software Engineer", "url": "https://jobs.example.test/1"}], True)])
        assert seo.rebuild_seo_snapshot().total_jobs == 1
        for path in paths:
            response = client.get(path)
            assert response.headers["cache-control"] == "public, max-age=30, s-maxage=120, stale-while-revalidate=300"
            assert "etag" in response.headers
        assert _cached_jobs.cache_info().currsize == 1


def test_signed_in_reads_never_use_shared_cache(server, provider):
    accounts.sign_in(server, provider, "cache-user")
    assert accounts.account(server)["authenticated"]
    for path in ("/api/jobs", "/api/companies", "/api/ghost-index", "/api/feed.xml"):
        response = server.get(path)
        assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
        assert "etag" not in response.headers


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(email, "send", lambda cfg, address, subject, body, **kw: sent.append((address, body, kw["unsubscribe"])))
    monkeypatch.setattr(email, "load", lambda: email.Config("resend", "sender@example.test", key="re_test"))
    return sent


@pytest.mark.parametrize("path,payload", [
    (SUBSCRIBE, ALERT), ("/api/events", {"event": "apply"}),
    ("/api/check-url", {"url": "https://boards.greenhouse.io/stripe/jobs/456"}),
])
def test_public_writes_need_one_configured_origin(outbox, server, monkeypatch, path, payload):
    monkeypatch.setattr(checker, "_fetch", lambda *_: pytest.fail("unexpected lookup"))
    for headers in ({}, {"Origin": "null"}, {"Origin": "https://other.example"},
                    [("Origin", ORIGIN), ("Origin", "https://other.example")]):
        assert server.post(path, json=payload, headers=headers).status_code == 403
    assert not outbox


@pytest.mark.parametrize("term", [
    "https://jobs.example", "EXAMPLE.TEST", "email@example.test", "foo://test", "a\nb", "a" * 101, "<tag>",
])
def test_query_alert_rejects_non_keyword_input(outbox, server, term):
    assert server.post(SUBSCRIBE, headers=HEADERS, json={**ALERT, "scope_value": term}).status_code == 422
    assert not outbox


def test_alias_budgets_probes_and_prefetch_safe_links(outbox, commerce):
    addresses = ("user.name+one@googlemail.com", "username@gmail.com", "u.sername+job@gmail.com", "user.name@gmail.com")
    assert len({email.canonical_email_hash(a) for a in addresses}) == 1
    assert email.canonical_email_hash("u+a@example.test") == email.canonical_email_hash("u@example.test")
    assert email.canonical_email_hash("u.s@example.test") != email.canonical_email_hash("us@example.test")
    for i, address in enumerate(addresses):
        term = f"custom-keyword-{i}"
        payload = {**ALERT, "email": address, "scope_value": term}
        response = commerce.post(SUBSCRIBE, json=payload, headers=HEADERS)
        assert response.status_code == 202 and response.json() == {"detail": alerts._PENDING}
        if i == 0:
            again = commerce.post(SUBSCRIBE, headers=HEADERS, json=payload)
            assert again.json() == response.json() and len(outbox) == 1
        assert term not in outbox[-1][1] and "your custom search alert" in outbox[-1][1]
    assert len(outbox) == 3
    with RUNTIME.db.read_tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM alert_deliveries WHERE kind='verify'")["n"] == 3
    for _, text, _ in outbox:
        confirm = text.splitlines()[1]
        for _ in range(2):
            view = commerce.get(confirm)
            assert view.status_code == 200 and 'method="post"' in view.text
            assert "no-store" in view.headers["cache-control"]
        assert commerce.post(confirm).status_code == 403
        with RUNTIME.db.read_tx() as tx:
            assert tx.one("SELECT verified_at FROM email_alerts WHERE verify_token_hash=?",
                          (token_hash(confirm.split("/")[-1]),))["verified_at"] is None
        assert commerce.post(confirm, headers=HEADERS).status_code == 200
        assert commerce.post(confirm, headers=HEADERS).status_code == 410
    RUNTIME.reset_limits()
    with RUNTIME.db.tx() as tx:
        tx.run("UPDATE alert_deliveries SET sent_at=?", (storage.iso_now(-timedelta(hours=1)),))
    for term in ("custom-keyword-0", "another search"):
        res = commerce.post(SUBSCRIBE, headers=HEADERS, json={**ALERT, "email": addresses[0], "scope_value": term})
        assert (res.status_code, res.json()) == (202, {"detail": alerts._PENDING})
    assert len(outbox) == 3
    stop = outbox[0][2]
    assert commerce.get(stop).status_code == commerce.get(stop).status_code == 200
    with RUNTIME.db.read_tx() as tx:
        assert len(tx.all("SELECT id FROM email_alerts WHERE verified_at IS NOT NULL")) == 3
    assert commerce.post(stop, data={"List-Unsubscribe": "One-Click"}).status_code == 200
    assert commerce.get(stop).status_code == 410


@pytest.mark.parametrize("budget", ["HOURLY", "DAILY"])
def test_global_verification_reservations_are_atomic(outbox, commerce, monkeypatch, budget):
    monkeypatch.setenv(f"SAAS_ALERT_GLOBAL_{budget}_CAP", "2")

    def subscribe(index):
        return commerce.post(SUBSCRIBE, headers=HEADERS, json={**ALERT, "email": f"reader{index}@example.test"})

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(subscribe, range(4)))
    assert all(r.status_code == 202 and r.json() == {"detail": alerts._PENDING} for r in responses)
    assert len(outbox) == 2
    with RUNTIME.db.read_tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM alert_deliveries WHERE kind='verify'")["n"] == 2


def test_pending_alert_after_public_host_change(outbox, server, monkeypatch):
    old = "https://old.example.test"
    monkeypatch.setenv("PUBLIC_BASE_URL", old)
    assert server.post(SUBSCRIBE, json=ALERT, headers={"Origin": old}).status_code == 202
    _, text, stop = outbox[0]
    confirm = text.splitlines()[1]
    assert confirm.startswith(old + "/alerts/confirm/")
    assert 'method="post"' in server.get(confirm).text
    path = urlsplit(confirm).path
    assert 'method="post"' in server.get(path, headers={"X-Forwarded-Host": urlsplit(old).netloc}).text
    monkeypatch.setenv("PUBLIC_BASE_URL", ORIGIN)
    moved = server.get(confirm, follow_redirects=False)
    assert moved.status_code == 410 and "Request a new alert" in moved.text
    assert "no-store" in moved.headers["cache-control"] and moved.headers["referrer-policy"] == "no-referrer"
    assert "location" not in moved.headers and urlsplit(confirm).path.split("/")[-1] not in moved.text
    assert 'method="post"' not in moved.text and f'href="{ORIGIN}/"' in moved.text
    assert server.get(path, headers={"X-Forwarded-Host": urlsplit(old).netloc}).status_code == 410
    stale_form = server.post(confirm, headers={"Origin": old})
    assert stale_form.status_code == 403 and "Request a new alert" in stale_form.text
    with RUNTIME.db.read_tx() as tx:
        assert not tx.one("SELECT verified_at FROM email_alerts")["verified_at"]
    assert len(outbox) == 1
    assert server.get(stop).status_code == 200
    assert server.post(stop, data={"List-Unsubscribe": "One-Click"}).status_code == 200
    assert server.get(stop).status_code == 410


def test_failed_confirmation_releases_budget(outbox, server, monkeypatch):
    monkeypatch.setenv("SAAS_ALERT_GLOBAL_HOURLY_CAP", "1")
    with monkeypatch.context() as fail:
        fail.setattr(email, "send", lambda *a, **kw: (_ for _ in ()).throw(OSError()))
        failed = server.post(SUBSCRIBE, json=ALERT, headers=HEADERS)
    with RUNTIME.db.read_tx() as tx:
        assert not tx.all("SELECT * FROM alert_deliveries")
    retry = server.post(SUBSCRIBE, json=ALERT, headers=HEADERS)
    assert failed.json() == retry.json() == {"detail": alerts._PENDING} and len(outbox) == 1


def test_existing_alert_consent_survives_recipient_backfill(empty_db, monkeypatch):
    address = "u.ser+jobs@googlemail.com"
    key = token_hash(address)
    with monkeypatch.context() as old:
        old.setattr(storage, "SCHEMA_VERSION", 4)
        empty_db.migrate()
        with empty_db.tx() as tx:
            tx.run("INSERT INTO email_alerts(id,email,email_hash,scope_type,scope_value,unsub_token_hash,created_at)"
                   " VALUES ('a',?,?,'company','Stripe','test','2026-01-01')", (address, key))
            tx.run("INSERT INTO alert_deliveries VALUES ('t',?,'verify','2026-01-01')", (key,))
            tx.run("INSERT INTO discovered_boards VALUES ('lever','Mixed',2,'2026-01-02'),('lever','mixed',3,'2026-01-01')")
    empty_db.migrate()
    with empty_db.read_tx() as tx:
        assert tx.all("SELECT slug,check_count,last_seen_at FROM discovered_boards") == [
            {"slug": "mixed", "check_count": 5, "last_seen_at": "2026-01-02"}]
        for table in ("email_alerts", "alert_deliveries"):
            assert tx.one(f"SELECT email_hash,recipient_hash FROM {table}") == {
                "email_hash": key, "recipient_hash": email.canonical_email_hash("user@gmail.com")}


def test_forwarding_uses_only_configured_hops(monkeypatch):
    def ip(chain):
        return client_ip(Request({"type": "http", "client": ("10.0.0.9", 1234),
                                  "headers": [(b"x-forwarded-for", chain.encode())]}))

    monkeypatch.delenv("GHOSTLESS_PROXY_SECRET", raising=False)
    monkeypatch.delenv("TRUSTED_PROXY_HOPS", raising=False)
    monkeypatch.setenv("CONTAINER_APP_NAME", "test")
    assert ip("192.0.2.1, 203.0.113.8") == "203.0.113.8"
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "2")
    assert ip("192.0.2.2, 203.0.113.8, 10.0.0.2") == "203.0.113.8"
    assert ip("invalid") == "10.0.0.9"
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "0")
    assert ip("203.0.113.8") == "10.0.0.9"


def test_forwarded_host_and_optional_proxy_secret(server, monkeypatch):
    monkeypatch.setenv("GHOSTLESS_PROXY_SECRET", "fixture-only")
    assert server.get("/auth/login", follow_redirects=False).status_code == 403
    headers = {"X-Ghostless-Proxy-Secret": "fixture-only", "X-Forwarded-Host": "other.example"}
    res = server.get("/auth/login", headers=headers, params={"next": "/?workspace=scouts", "code": "discard"},
                     follow_redirects=False)
    assert res.status_code == 302 and "set-cookie" not in res.headers and res.headers["cache-control"] == "no-store"
    assert res.headers["location"] == ORIGIN + "/auth/login?next=%2F%3Fworkspace%3Dscouts"
    with RUNTIME.db.read_tx() as tx:
        assert not tx.one("SELECT 1 FROM login_states")
    headers["Host"] = "alias.example"
    redirect = server.get("/auth/login", params={"next": "//external.example"}, headers=headers, follow_redirects=False)
    url = urlsplit(redirect.headers["location"])
    assert url.netloc == "testserver" and parse_qs(url.query) == {"next": ["/"]}
    assert "set-cookie" not in redirect.headers
    headers["X-Forwarded-Host"] = urlsplit(ORIGIN).netloc
    start = server.get(res.headers["location"], headers=headers, follow_redirects=False)
    assert start.status_code == 302 and "set-cookie" in start.headers
    assert parse_qs(urlsplit(start.headers["location"]).query)["redirect_uri"] == [ORIGIN + "/auth/callback"]


def test_event_limits_and_buffered_discovery(commerce, monkeypatch):
    checker._cache.clear()
    monkeypatch.setattr(checker, "MAX_DISCOVERED_BOARDS", 1)
    monkeypatch.setattr(checker, "_fetch", lambda url: {"id": "23", "title": "Backend Engineer"})
    for slug in ("MixedCase", "MixedCase", "Another"):
        response = commerce.post("/api/check-url", headers=HEADERS,
                                 json={"url": f"https://boards.greenhouse.io/{slug}/jobs/23"})
        assert response.status_code == 200
    for path in ("/check/greenhouse/MixedCase/23", "/check/greenhouse/MixedCase/23/card.png"):
        page = commerce.get(path)
        assert page.headers["x-robots-tag"] == "noindex, nofollow"
        if not path.endswith(".png"):
            assert 'content="noindex, follow"' in page.text
    assert commerce.post("/api/events", headers=HEADERS, json={"event": "x" * 41}).status_code == 422
    assert commerce.post("/api/events", headers=HEADERS, content=b"x" * 65537).status_code == 413
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    for i in range(121):
        response = commerce.post("/api/events", json={"event": "apply"},
                                 headers={**HEADERS, "X-Forwarded-For": f"192.0.2.{i+1}, 203.0.113.8"})
        assert response.status_code == (200 if i < 120 else 429)
    assert RUNTIME.event_totals()["applies"] == 120
    if RUNTIME.db.postgres:
        with RUNTIME.db.read_tx() as tx:
            assert tx.all("SELECT slug,check_count FROM discovered_boards") == [{"slug": "mixedcase", "check_count": 1}]
            assert not tx.all("SELECT * FROM public_daily_events")
        RUNTIME.flush_events()
        RUNTIME.flush_events()
        with RUNTIME.db.read_tx() as tx:
            assert tx.one("SELECT count FROM public_daily_events WHERE event_name='applies'")["count"] == 120
        assert RUNTIME.event_totals()["applies"] == 120


def test_self_hosted_company_requires_public_https(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "private.db"))
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "0")
    monkeypatch.setenv("JOBOS_DEMO", "0")
    monkeypatch.setenv("SAAS_ENABLED", "0")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setattr(scout_ai, "resolve_pinned", lambda *a: pytest.fail("unexpected network access"))
    with TestClient(app) as client:
        for url in ("http://169.254.169.254/", "https://169.254.169.254/", "https://localhost/", "https://127.0.0.1/"):
            assert client.post("/api/companies", json={"name": "Test", "career_url": url}).status_code == 422
        monkeypatch.setattr(scout_ai, "resolve_pinned", lambda *a: [(socket.AF_INET, ("10.0.0.1", 443))])
        assert client.post("/api/companies", json={"name": "Test", "career_url": "https://careers.example.test/"}).status_code == 422
    for url in ("http://boards.greenhouse.io/test", "https://example.test/boards.greenhouse.io/test",
                "https://jobs.lever.co.other.test/test", "https://example.test/?url=jobs.ashbyhq.com/test"):
        assert bootstrap.detect_ats_from_url(url) == ("portal_only", None)
    assert bootstrap.detect_ats_from_url("https://jobs.lever.co/paytm")[0] == "lever"


def test_feed_dns_pinning_and_no_redirects(monkeypatch):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(302, headers={"Location": "https://other.example/"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
            cfg = {"url": "https://api.lever.co/v0/postings/test", "type": "lever"}
            result = await scanner.fetch_feed(client, {}, asyncio.Semaphore(1), {"name": "Test"}, cfg)
            assert not result[-1]
            for value in ("127.0.0.1", "10.0.0.1", "169.254.169.254"):
                monkeypatch.setattr(socket, "getaddrinfo", lambda *a, ip=value, **kw: [(socket.AF_INET, 1, 6, "", (ip, 443))])
                with pytest.raises(scout_ai.PlannerError):
                    await bootstrap.pinned_request(client, "GET", cfg["url"])

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(socket.AF_INET, 1, 6, "", ("8.8.8.8", 443))])
    asyncio.run(run())
    [request] = calls
    assert request.url.host == "8.8.8.8" and request.headers["Host"] == request.extensions["sni_hostname"] == "api.lever.co"


def test_tracker_untrusted_cells_are_literal_text(tmp_path, monkeypatch):
    path = tmp_path / "tracker.xlsx"
    book = openpyxl.Workbook()
    book.active.title = "Applications"
    book.active.append(["Heading"] * 9)
    book.save(path)
    book.close()
    monkeypatch.setattr(applier, "TRACKER_XLSX", path)
    values = ["=HYPERLINK", "  +text", "-text", "\t@text"]
    applier.append_to_job_tracker(*values)
    book = openpyxl.load_workbook(path)
    for col, original in zip((2, 3, 5, 9), values, strict=True):
        cell = book.active.cell(2, col)
        assert cell.data_type == "s" and cell.value == "'" + original
    book.close()


def test_svg_sandbox_and_fresh_html_nonces(server):
    for path in ("/companies/stripe/badge.svg", "/report/badge.svg", "/internships/badge.svg", "/og-image.svg"):
        res = server.get(path)
        assert res.status_code == 200 and res.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    for path in ("/", "/check", "/report", "/companies/stripe", "/internships", "/pricing", "/terms", "/privacy"):
        nonces = set()
        for _ in range(2):
            res = server.get(path)
            directive = res.headers["content-security-policy"].split("script-src ")[1].split(";")[0]
            nonce = re.fullmatch(r"'self' 'nonce-([a-zA-Z0-9_-]{32})'", directive)[1]
            nonces.add(nonce)
            tags = PageMetadata(res.text).tags
            assert {a.get("nonce") for tag, a in tags if tag == "script"} == {nonce}
            assert not any(attr.startswith("on") for _, attrs in tags for attr in attrs)
        assert len(nonces) == 2
