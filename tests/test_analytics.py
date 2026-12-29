import asyncio
import hmac
import json
import re
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from jobos import analytics, checker, history, server
from jobos.saas import data as saas_data
from jobos.server import app
from storage_fixtures import empty_db as empty_db, live_env as live_env

ORIGIN = {"Origin": "https://testserver", "User-Agent": "Mozilla/5.0 Chrome Windows"}
ADMIN_TOKEN = "test-only-admin-token-not-secret"


def test_home_head_matches_get_without_counting_a_visit(live_env):
    with TestClient(app, base_url="https://testserver", headers=ORIGIN) as client:
        head = client.head("/", follow_redirects=False)
        assert head.status_code == 200 and not head.content
        analytics.buffer.flush()
        summary = analytics.query_admin_metrics(history.get_history_db())["summary"]
        assert summary["page_views"] == summary["unique_visitors_sum"] == 0
        get = client.get("/")
        assert get.status_code == 200 and len(get.content) == int(head.headers["content-length"]) > 0
        for name in ("content-type", "cache-control", "x-content-type-options", "strict-transport-security",
                     "referrer-policy", "x-frame-options"):
            assert head.headers[name] == get.headers[name]
        csp = "content-security-policy"
        nonce = r"'nonce-[\w-]+'"
        assert re.search(nonce, head.headers[csp]) and head.headers[csp] != get.headers[csp]
        assert re.sub(nonce, "", head.headers[csp]) == re.sub(nonce, "", get.headers[csp])
        analytics.buffer.flush()
        summary = analytics.query_admin_metrics(history.get_history_db())["summary"]
        assert summary["page_views"] == summary["unique_visitors_sum"] == 1
        assert client.post("/").status_code == client.head("/api/jobs").status_code == 405
        assert client.head("/missing").status_code == 404


def test_head_stays_opt_in_for_get_only_routes(live_env):
    # FastAPI 0.170+ would otherwise run these GET endpoints, including cacheable index reads, for HEAD.
    with TestClient(app, base_url="https://testserver", headers=ORIGIN) as client:
        for path in ("/api/jobs", "/api/companies", "/api/companies?picker=1", "/api/ghost-index", "/api/feed.xml", "/healthz", "/companies"):
            head = client.head(path)
            assert (head.status_code, head.headers["allow"], head.headers["x-frame-options"]) == (405, "GET", "DENY")
            assert client.get(path).status_code == 200
        assert client.head("/").status_code == client.head("/static/js/core.js").status_code == 200


def _http_errors(caplog):
    counts = {}
    for record in caplog.records:
        if record.name != analytics.__name__ or not record.message.startswith("http_errors "):
            continue
        match = re.fullmatch(r"http_errors status=(\d+) count=(\d+) families=(.+)", record.message)
        assert match
        status, total, groups = match.groups()
        assert status not in counts
        counts[status] = json.loads(groups)
        assert sum(counts[status].values()) == int(total)
    return counts


def test_http_errors_batch_by_route_without_request_values_or_history(live_env, caplog, monkeypatch):
    monkeypatch.setattr(history, "open_history_db", lambda _: None)
    headers = {"User-Agent": "private-agent", "Cookie": "session=private-cookie", "Authorization": "Bearer private-auth",
               "Referer": "https://private-site.test/", "X-Forwarded-For": "192.0.2.77"}
    with TestClient(app, headers=headers) as client:
        for i in range(12):
            response = client.get(f"/companies/private-{i}?q=private-query")
            assert response.status_code == 404 and response.headers["cache-control"] == "no-store"
            assert 'href="/"' in response.text
        assert client.get("/static/js/private-file.js").status_code == 404
        assert client.get("/private-page").status_code == 404
        assert client.get("/api/private-endpoint").status_code == 404
        assert client.get("/auth/login?next=private-return").status_code == 404
        assert client.get("/api/admin/metrics").status_code == 404
        assert client.get("/api/companies/private-name/contacts").status_code == 404
        method = client.post("/api/jobs", content="private-body")
        assert method.status_code == 405 and "GET" in method.headers["allow"]
        assert client.post("/static/js/bootstrap.js").status_code == 405
        assert client.get("/api/jobs?page_size=0").status_code == 422
        assert client.get("/").status_code == 200
        assert not _http_errors(caplog)
        analytics.buffer.flush()
        analytics.buffer.flush()
    assert _http_errors(caplog) == {
        "404": {"company_detail": 12, "static": 1, "unmatched": 1, "unmatched_api": 1,
                "auth_disabled": 1, "admin_disabled": 1, "feature_disabled": 1},
        "405": {"jobs_api": 1, "static": 1},
    }
    assert "private-" not in caplog.text and "192.0.2.77" not in caplog.text


def test_http_errors_preserve_failures_and_flush_at_shutdown(live_env, caplog, monkeypatch):
    monkeypatch.setitem(server.LIVE_INDEX_STATE, "running", True)
    monkeypatch.setattr(checker, "_fetch", Mock(side_effect=TimeoutError("private-timeout")))
    with TestClient(app) as client:
        cold = client.get("/jobs/india")
        assert cold.status_code == 503 and cold.headers["retry-after"] == "60"
        assert cold.headers["cache-control"] == "no-store"
        receipt = client.get("/check/greenhouse/private-board/718009")
        assert receipt.status_code == 502 and "Check another link" in receipt.text
        with patch.object(server, "_collect_live_metrics", side_effect=RuntimeError("private-failure")):
            with pytest.raises(RuntimeError, match="private-failure"):
                client.get("/healthz")
            silent = TestClient(app, raise_server_exceptions=False)
            try:
                assert silent.get("/healthz").status_code == 500
            finally:
                silent.close()
        assert client.get("/healthz").status_code == 200
        assert not _http_errors(caplog)
    assert _http_errors(caplog) == {
        "500": {"health": 2}, "502": {"receipt": 1}, "503": {"jobs_hub": 1},
    }
    assert "private-" not in caplog.text and "718009" not in caplog.text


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


def test_rollup_window_distinguishes_missing_days_and_unlinked_outcomes(empty_db, monkeypatch):
    db = empty_db
    db.migrate()
    now = datetime(2026, 5, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(analytics, "datetime", Mock(now=Mock(return_value=now)))
    with db.tx() as tx:
        tx.run("INSERT INTO public_daily_events VALUES ('2026-04-01','applies',70),"
               "('2026-05-01','server_only_publication',1)")
        tx.run("INSERT INTO funnel_daily_rollups VALUES "
               "('2026-04-01','unique_visitors','all',2), ('2026-05-01','unique_visitors','all',1),"
               "('2026-04-01','alert_requested','region',1), ('2026-05-01','alert_confirmed','region',2),"
               "('2026-05-01','company_request','found',1), ('2026-05-01','company_request','not_found',3),"
               "('2026-04-01','search','all',4), ('2026-04-01','search_zero','all',1),"
               "('2026-05-02','search','all',99)")
        tx.run("INSERT INTO funnel_query_daily VALUES ('2026-04-01','Data roles',1,0),"
               "('2026-05-02','Data roles',99,0)")
    report = analytics.query_admin_metrics(db, 31)
    summary, coverage = report["summary"], report["coverage"]
    assert summary["daily_visitor_buckets_sum"] == summary["unique_visitors_sum"] == 3
    assert coverage["days_with_rollups"] == 2
    assert coverage["by_metric"]["company_request"]["days_with_events"] == 1
    assert coverage["by_metric"]["unique_visitors"] == {
        "first_day": "2026-04-01", "last_day": "2026-05-01", "days_with_events": 2}
    assert summary["direct_apply_clicks"] == 0 and "direct_apply" not in coverage["by_metric"]
    assert "server_only_publication" not in json.dumps(report)
    assert summary["zero_result_rate_pct"] == summary["company_request_found_pct"] == 25
    assert coverage["search_categories_start_day"] == "2026-04-02" and report["top_searches"] == []
    assert report["funnel_conversion_pct"]["alert_confirm_rate"] is None
    today = analytics.query_admin_metrics(db, 1)["summary"]
    assert today["alert_confirmed"] == 2 and today["alert_requested"] == 0
    assert today["searches"] == 0 and today["zero_result_rate_pct"] is None


def test_public_pings_are_not_search_conversions(live_env, monkeypatch):
    monkeypatch.setenv("GHOSTLESS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app, base_url="https://testserver", headers=ORIGIN) as client:
        assert client.post("/api/events", json={"event": "server_only_publication"}).status_code == 400
        for agent in ("", "HeadlessChrome", "Googlebot", "python-requests/2"):
            headers = {"User-Agent": agent}
            assert client.get("/api/jobs?q=private-marker", headers=headers).status_code == 200
            for event in ("filter_search", "saved_search", "apply"):
                assert not client.post("/api/events", json={"event": event}, headers=headers).json()["counted"]
        for params in ({"loc": "india"}, {"q": "private-marker"}, {"q": "private-marker", "page": 2}):
            assert client.get("/api/jobs", params=params).status_code == 200
        for event in ("filter_search", "filter_search", "saved_search"):
            assert client.post("/api/events", json={"event": event}).json()["counted"]
        for surface in ("openings", "company_page", "unknown", "openings", "check"):
            assert client.post("/api/events", json={"event": "apply", "surface": surface}).json()["counted"]
        assert client.get("/api/stats/live").json()["events"]["searches"] == 2
        analytics.buffer.flush()
        report = client.get("/api/admin/metrics", headers={"Authorization": "Bearer " + ADMIN_TOKEN}).json()
        summary = report["summary"]
        assert summary["searches"] == summary["saved_search_events"] == 1
        assert summary["filter_search_events"] == 2 and summary["direct_apply_clicks"] == 5
        assert report["direct_apply_by_surface"] == {"openings": 2, "company_page": 1, "unknown": 1, "check": 1}
        assert report["funnel_conversion_pct"]["search_to_direct_apply"] is None
        assert report["funnel_conversion_pct"]["visitor_to_search"] is None
        assert "private-marker" not in json.dumps(report) and not client.cookies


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


def test_account_repeat_rate_uses_only_opted_in_days_within_week(empty_db, monkeypatch):
    empty_db.migrate()
    clock = datetime(2026, 5, 3, 23, 59, tzinfo=UTC)
    monkeypatch.setattr(saas_data, "iso_now", lambda delta=timedelta(): (clock + delta).isoformat())

    def opt_in(subject):
        account_id = saas_data.sign_in(empty_db, "https://issuer.test", subject)["account_id"]
        saas_data.update_profile(empty_db, account_id, 1, {"metrics_opt_in": True})
        return account_id

    previously_active = opt_in("prior")
    repeat = opt_in("repeat")
    same_day = opt_in("same-day")
    future_only = opt_in("future")

    def record_actions(*account_ids):
        with empty_db.tx() as tx:
            for account_id in account_ids:
                saas_data.record_action(tx, account_id, "scout_saved")

    record_actions(previously_active)
    clock = datetime(2026, 5, 4, tzinfo=UTC)
    record_actions(previously_active, repeat, same_day, same_day)
    today = datetime(2026, 5, 10, 23, 59, tzinfo=UTC)
    clock = today
    record_actions(repeat)
    clock = today + timedelta(minutes=1)
    record_actions(same_day, future_only)
    clock = today

    report = saas_data.metrics_report(empty_db)
    assert report["active_accounts_last_7_days"] == 3
    assert report["returning_accounts_last_7_days"] == 2
    assert report["repeat_accounts_last_7_days"] == 1
    assert report["repeat_account_rate_last_7_days_pct"] == 33.3

    saas_data.update_profile(empty_db, repeat, 2, {"metrics_opt_in": False})
    record_actions(repeat)
    report = saas_data.metrics_report(empty_db)
    assert report["active_accounts_last_7_days"] == 2
    assert report["returning_accounts_last_7_days"] == 1
    assert report["repeat_accounts_last_7_days"] == 0
    assert report["repeat_account_rate_last_7_days_pct"] == 0.0

    for account_id in (previously_active, same_day):
        saas_data.update_profile(empty_db, account_id, 2, {"metrics_opt_in": False})
    report = saas_data.metrics_report(empty_db)
    assert report["active_accounts_last_7_days"] == 0
    assert report["returning_accounts_last_7_days"] == 0
    assert report["repeat_accounts_last_7_days"] == 0
    assert report["repeat_account_rate_last_7_days_pct"] is None
