import asyncio
import hmac
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from jobos import analytics, history, server
from jobos.server import app
from storage_fixtures import empty_db as empty_db, live_env as live_env

ORIGIN = {"Origin": "https://testserver", "User-Agent": "Mozilla/5.0 Chrome Windows"}
ADMIN_TOKEN = "test-only-admin-token-not-secret"


def test_periodic_flush_retries_without_losing_or_repeating_events(empty_db, monkeypatch):
    db = empty_db
    db.migrate()
    service = analytics.AnalyticsBuffer()
    service.db = db
    monkeypatch.setattr(analytics, "buffer", service)
    service.flush()
    service.search("backend", "india", True)
    transaction = db.tx
    attempts = 0

    def intermittent(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            service.search("backend", "india", False)
            raise TimeoutError()
        return transaction(**kwargs)

    with monkeypatch.context() as m:
        m.setattr(db, "tx", intermittent)
        m.setattr(asyncio, "sleep", AsyncMock(side_effect=[None, None, None, asyncio.CancelledError]))
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(server._flush_loop())
    report = analytics.query_admin_metrics(db)
    assert report["summary"]["searches"] == 2
    assert report["top_searches"] == [{"query": "Backend engineering", "searches": 2, "zero_results": 1}]


def test_daily_dedup_rotation_and_retention(empty_db, monkeypatch):
    db = empty_db
    db.migrate()
    service = analytics.AnalyticsBuffer()
    service.db = db
    day = datetime.now(UTC).date()
    request = Request({"type": "http", "client": ("192.0.2.8", 8888),
                       "headers": [(b"user-agent", b"Chrome Windows private-browser-marker")],
                       "route": type("Route", (), {"path": "/"})()})
    hashes = []
    for n in (0, 1, 2):
        current = (day + timedelta(days=n)).isoformat()
        monkeypatch.setattr(analytics, "_day", lambda current=current: current)
        service.flush()
        for _ in range(2):
            service.visit(request, 200, "text/html")
            service.flush()
        with db.read_tx() as tx:
            assert tx.one("SELECT count FROM funnel_daily_rollups WHERE day=? AND metric='unique_visitors'", (current,))["count"] == 1
            assert tx.one("SELECT count FROM funnel_daily_rollups WHERE day=? AND metric='page_view'", (current,))["count"] == 2
            hashes.append(tx.one("SELECT visitor_hash FROM funnel_daily_visitors WHERE day=?", (current,))["visitor_hash"])
            assert tx.all("SELECT day FROM analytics_daily_salts") == [{"day": current}]
    assert len(set(hashes)) == 3 and all(len(h) == 16 for h in hashes)
    with db.read_tx() as tx:
        assert len(tx.all("SELECT * FROM funnel_daily_visitors")) == 2


def test_admin_dark_by_default_and_bearer_only(live_env, monkeypatch):
    headers = {"Authorization": "Bearer " + ADMIN_TOKEN}
    with TestClient(app) as client:
        for path in ("/api/admin/metrics", "/api/admin/company-requests"):
            disabled = client.get(path + "?days=bad", headers=headers)
            assert disabled.status_code == 404 and disabled.headers["cache-control"] == "no-store"
        monkeypatch.setenv("GHOSTLESS_ADMIN_TOKEN", ADMIN_TOKEN[:-1])
        assert client.get("/api/admin/metrics", headers={"Authorization": "Bearer " + ADMIN_TOKEN[:-1]}).status_code == 404
        monkeypatch.setenv("GHOSTLESS_ADMIN_TOKEN", ADMIN_TOKEN)
        for path in ("/api/admin/metrics", "/api/admin/company-requests"):
            assert client.get(path).status_code == 401
            assert client.get(path + "?token=" + ADMIN_TOKEN, headers=headers).status_code == 401
            assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
            response = client.get(path, headers=headers)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            assert ADMIN_TOKEN not in response.text
        assert client.get("/api/admin/metrics?days=200", headers=headers).json()["window_days"] == 90


def test_admin_throttle_precedes_token_comparison(live_env, monkeypatch):
    monkeypatch.setenv("GHOSTLESS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app) as client:
        for _ in range(10):
            assert client.get("/api/admin/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
        with patch("jobos.admin_routes.hmac", wraps=hmac) as mac:
            for path in ("/api/admin/metrics", "/api/admin/company-requests"):
                response = client.get(path, headers={"Authorization": "Bearer " + ADMIN_TOKEN})
                assert response.status_code == 429 and response.headers["cache-control"] == "no-store"
            mac.compare_digest.assert_not_called()


def test_nonblocking_counts_preserve_query_privacy(live_env, monkeypatch):
    monkeypatch.setenv("GHOSTLESS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app, headers=ORIGIN) as client:
        db = history.get_history_db()
        with monkeypatch.context() as offline:
            def forbidden(*args, **kwargs):
                raise AssertionError("guest read touched history storage")

            offline.setattr(db, "tx", forbidden)
            assert not client.get("/").cookies
            client.get("/check")
            client.get("/report", headers={"User-Agent": "facebookexternalhit"})
            client.get("/api/jobs", params={"q": "backend india", "source": "extension"})
            client.get("/api/jobs?q=engineer&page=2")
            for text in ("name@example.test", "https://example.test", "123456789", "Private Person", "personal-marker"):
                client.get("/api/jobs", params={"q": text})
            client.get("/api/feed.xml", headers={"User-Agent": "Slackbot-RSS"})
            client.get("/api/feed.xml", headers={"User-Agent": "Googlebot"})
            client.post("/api/check-url", json={"url": "https://www.linkedin.com/jobs/view/137"})
            client.post("/api/events", json={"event": "apply", "surface": "openings"})
            assert client.post("/api/events", json={"event": "apply", "surface": "personal-marker"}).status_code == 422
        with db.read_tx() as tx:
            assert not tx.all("SELECT * FROM funnel_daily_rollups")
        analytics.buffer.flush()
        result = client.get("/api/admin/metrics", headers={"Authorization": "Bearer " + ADMIN_TOKEN}).json()
        summary = result["summary"]
        assert summary["searches"] == summary["zero_result_searches"] == 6
        assert summary["page_views"] == 2
        assert summary["rss_hits"] == summary["extension_lookups"] == summary["direct_apply_clicks"] == 1
        assert result["check_url_by_ats"] == {"unsupported": 1}
        assert result["top_searches"] == result["top_zero_result_searches"] == [
            {"query": "Backend engineering · India", "searches": 1, "zero_results": 1}]
        data = json.dumps(result)
        assert not any(text in data for text in ("example.test", "Private Person", "private-browser-marker",
                                                 "123456789", "personal-marker", "backend india", "testclient"))
        with db.tx() as tx:
            tx.run("INSERT INTO funnel_query_daily VALUES ('2001-01-01','expired',1,0)")
        analytics.buffer.record("page_view", "home")
        analytics.buffer.flush()
        with db.read_tx() as tx:
            assert not tx.one("SELECT * FROM funnel_query_daily WHERE query_norm='expired'")
