"""Focused unit & API tests for JobOS scoring, demo seeder, diagnostics, and FastAPI endpoints."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobos.demo_seed import seed_demo_db
from jobos.doctor import run_doctor
from jobos.scanner import score_job
from jobos.server import app


@pytest.fixture()
def demo_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Isolated FastAPI client backed by a fresh temp SQLite DB with synthetic data."""
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "test_jobos.db"))
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    seed_demo_db()
    with TestClient(app) as client:
        yield client


def test_score_job_default_swe_and_ghost_penalty() -> None:
    company = {"tier": "Tier 1 - FAANG", "conns": 2, "recs": 1}
    fresh_score, fresh_label, lane, mode, reasons = score_job(
        company, "Senior Backend Software Engineer", "Bengaluru, India (Hybrid)", "greenhouse", age_days=0, prefs={}
    )
    assert fresh_score >= 80
    assert fresh_label == "HOT"
    assert lane == "AUTO_FORM"
    assert mode == "Hybrid"
    assert "Fresh ≤24h" in reasons

    stale_score, _, _, _, stale_reasons = score_job(
        company, "Senior Backend Software Engineer", "Bengaluru, India", "greenhouse", age_days=45, prefs={}
    )
    assert stale_score < fresh_score
    assert "Stale 30d+" in stale_reasons

    # US-only filtered out by default
    us_score, *_ = score_job(
        company,
        "Senior Backend Software Engineer",
        "San Francisco, California, USA",
        "greenhouse",
        age_days=0,
        prefs={},
    )
    assert us_score == -1


def test_score_job_custom_profile_preferences() -> None:
    company = {"tier": "Tier 1", "conns": 0, "recs": 0}
    pm_prefs = {
        "include_keywords": ["product manager", "group pm"],
        "exclude_keywords": ["intern", "vp"],
        "strong_skills": ["ai", "payments"],
        "allow_us_only": True,
    }
    score, label, _, _, reasons = score_job(
        company, "Senior AI Product Manager", "San Francisco, USA", "ashby", age_days=1, prefs=pm_prefs
    )
    assert score >= 75
    assert label == "HOT"
    assert "Core Role Match" in reasons and "US" in reasons


def test_demo_api_filters_status_csv_and_security_headers(demo_client: TestClient) -> None:
    r_health = demo_client.get("/healthz")
    assert r_health.status_code == 200
    assert r_health.json()["ok"] is True
    assert r_health.json()["companies"] == 10
    assert r_health.headers["x-content-type-options"] == "nosniff"
    assert r_health.headers["x-frame-options"] == "SAMEORIGIN"

    r_stats = demo_client.get("/api/stats")
    assert r_stats.status_code == 200
    assert r_stats.json()["total_companies"] == 10

    # Ghost filter removes the 48-day-old evergreen listing
    r_all = demo_client.get("/api/jobs?page_size=50")
    r_no_ghost = demo_client.get("/api/jobs?freshness=no_ghost&page_size=50")
    assert r_no_ghost.json()["total"] == r_all.json()["total"] - 1

    # One-per-company deduplicates multi-role companies
    r_one = demo_client.get("/api/jobs?one_per_company=true&page_size=50")
    companies = [j["company_name"] for j in r_one.json()["items"]]
    assert len(companies) == len(set(companies))

    # Status update persists in isolated DB
    first_hash = r_all.json()["items"][0]["job_hash"]
    r_patch = demo_client.patch(f"/api/jobs/{first_hash}/status", json={"status": "SAVED"})
    assert r_patch.status_code == 200 and r_patch.json()["status"] == "SAVED"
    assert demo_client.get("/api/stats").json()["saved_jobs"] == 1

    # CSV export
    r_csv = demo_client.get("/api/export/csv?min_score=0&limit=5")
    assert r_csv.status_code == 200
    assert r_csv.headers["content-type"].startswith("text/csv")
    assert r_csv.text.splitlines()[0].startswith("company,tier,title,")

    # Preferences read endpoint
    r_prefs = demo_client.get("/api/preferences")
    assert r_prefs.status_code == 200
    assert "include_keywords" in r_prefs.json()


def test_doctor_runs_cleanly_against_isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "doc.db"))
    seed_demo_db()
    report = run_doctor()
    assert report["ok"] is True
    by_name = {c["name"]: c["status"] for c in report["checks"]}
    assert by_name["python"] == "OK"
    assert by_name["database"] == "OK"


def test_webhook_alerts_ssrf_guard_and_formatting() -> None:
    import json
    from jobos.alerts import send_hot_jobs_alert, validate_webhook_url

    with pytest.raises(ValueError, match="https://"):
        validate_webhook_url("http://hooks.slack.com/services/T/B/K")
    with pytest.raises(ValueError, match="loopback"):
        validate_webhook_url("https://127.0.0.1/hook")
    with pytest.raises(ValueError, match="loopback"):
        validate_webhook_url("https://169.254.169.254/latest/meta-data/")

    sent_payloads: list[dict] = []

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

    def _opener(req, timeout=4.0):
        sent_payloads.append(json.loads(req.data.decode("utf-8")))
        return _Resp()

    res = send_hot_jobs_alert(
        [
            {
                "company_name": "Stripe",
                "title": "Backend SWE",
                "location": "Bengaluru",
                "fit_score": 92,
                "url": "https://stripe.com/jobs/1",
            }
        ],
        webhook_url="https://discord.com/api/webhooks/1/abc",
        opener=_opener,
    )
    assert res is not None and res.sent is True
    assert "Ghostless" in sent_payloads[0]["content"] and "Stripe" in sent_payloads[0]["content"]


def test_public_demo_session_isolation_autofill_and_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOS_DEMO", "1")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "base.db"))
    monkeypatch.setenv("JOBOS_DEMO_SESSIONS_DIR", str(tmp_path / "sessions"))

    with TestClient(app) as visitor_a, TestClient(app) as visitor_b:
        jobs_a = visitor_a.get("/api/jobs?page_size=50").json()
        jobs_b = visitor_b.get("/api/jobs?page_size=50").json()
        assert jobs_a["total"] == 14
        assert jobs_b["total"] == 14

        first_hash = jobs_a["items"][0]["job_hash"]
        assert visitor_a.patch(f"/api/jobs/{first_hash}/status", json={"status": "SKIPPED"}).status_code == 200
        assert visitor_a.get("/api/jobs?page_size=50").json()["total"] == 13
        assert visitor_b.get("/api/jobs?page_size=50").json()["total"] == 14

        r_apply = visitor_a.post(f"/api/apply/{first_hash}", json={"live": False})
        assert r_apply.status_code == 200
        assert r_apply.json()["status"] == "DEMO_DRY_RUN"

        r_scan = visitor_a.post("/api/scan")
        assert r_scan.status_code == 200
        assert r_scan.json()["started"] is False
        assert r_scan.json()["demo"] is True

        assert visitor_a.put("/api/preferences", json={"include_keywords": ["rust"]}).status_code == 200
        assert visitor_a.get("/api/preferences").json()["include_keywords"] == ["rust"]
        assert visitor_b.get("/api/preferences").json()["include_keywords"] == []

        r_add = visitor_a.post("/api/companies", json={"name": "Acme Demo", "career_url": "http://127.0.0.1:1/nope"})
        assert r_add.status_code == 200 and r_add.json()["ok"] is True
        assert visitor_a.get("/api/stats").json()["total_companies"] == 11
        assert visitor_b.get("/api/stats").json()["total_companies"] == 10


def test_ghost_xray_tiers_hidden_repost_and_repost_increment() -> None:
    from datetime import datetime, timedelta, UTC
    from jobos.ghost_xray import compute_ghost_xray

    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)

    # FRESH: <=3d, 0 reposts
    fresh = compute_ghost_xray(
        (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now=now,
    )
    assert fresh["freshness_tier"] == "FRESH"
    assert fresh["days_open"] == 2
    assert fresh["repost_count"] == 0

    # ACTIVE: 4..21d
    active = compute_ghost_xray(
        (now - timedelta(days=12)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now - timedelta(days=12)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now=now,
    )
    assert active["freshness_tier"] == "ACTIVE"
    assert active["days_open"] == 12

    # AGING: 22..45d without hidden repost
    aging = compute_ghost_xray(
        (now - timedelta(days=33)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now=now,
    )
    assert aging["freshness_tier"] == "AGING"
    assert aging["days_open"] == 33

    # GHOST by age (>45d)
    old_ghost = compute_ghost_xray(
        (now - timedelta(days=52)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now - timedelta(days=52)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now=now,
    )
    assert old_ghost["freshness_tier"] == "GHOST"
    assert "52d" in old_ghost["ghost_reason"]

    # GHOST by hidden repost (updated_at - first_published_at >= 21d even if <45d total)
    hidden_repost = compute_ghost_xray(
        (now - timedelta(days=28)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        prev_updated_at=(now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        prev_repost_count=0,
        now=now,
    )
    assert hidden_repost["freshness_tier"] == "GHOST"
    assert hidden_repost["is_hidden_repost"] is True
    assert hidden_repost["repost_count"] == 1
    assert "Hidden repost" in hidden_repost["ghost_reason"]


def test_ats_ssrf_allowlist_and_public_catalog() -> None:
    from jobos.ghost_xray import validate_ats_url
    from jobos.live_index import load_public_catalog

    # Allowed official ATS JSON hosts
    assert validate_ats_url("https://boards-api.greenhouse.io/v1/boards/stripe/jobs?content=false").startswith(
        "https://"
    )
    assert validate_ats_url("https://api.ashbyhq.com/posting-api/job-board/openai").startswith("https://")
    assert validate_ats_url("https://api.lever.co/v0/postings/cred?mode=json").startswith("https://")
    assert validate_ats_url("https://api.smartrecruiters.com/v1/companies/Wise/postings").startswith("https://")

    # Blocked SSRF vectors
    for bad in [
        "http://boards-api.greenhouse.io/v1/boards/stripe/jobs",
        "https://127.0.0.1/v1/boards/stripe/jobs",
        "https://169.254.169.254/latest/meta-data/",
        "https://evil.example.com/v1/boards/stripe/jobs",
        "https://user:pass@boards-api.greenhouse.io/v1/boards/stripe/jobs",
        "https://boards-api.greenhouse.io.evil.com/jobs",
    ]:
        with pytest.raises(ValueError):
            validate_ats_url(bad)

    catalog = load_public_catalog()
    assert len(catalog) >= 120
    for board in catalog:
        validate_ats_url(board["url"])


def test_live_index_isolation_ghost_index_rss_events_and_ui(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import json
    import xml.etree.ElementTree as ET
    from datetime import datetime, timedelta, UTC
    import httpx
    from jobos.live_index import refresh_live_index

    db_file = tmp_path / "live_public.db"
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_DB_PATH", str(db_file))
    monkeypatch.delenv("JOBOS_DEMO", raising=False)

    # Create a tiny deterministic catalog pointing to allowlisted ATS hosts (mocked in-memory)
    cat_path = tmp_path / "mini_catalog.json"
    cat_path.write_text(
        json.dumps(
            {
                "boards": [
                    {
                        "name": "Stripe",
                        "ats_type": "greenhouse",
                        "slug": "stripe",
                        "url": "https://boards-api.greenhouse.io/v1/boards/stripe/jobs?content=false",
                        "tier": "Tier 1 - Global Fintech",
                        "domain": "Payments",
                        "comp_band": "$220k-$340k",
                        "market": "India / US",
                        "regions": "India,US",
                        "career_url": "https://stripe.com/jobs",
                    },
                    {
                        "name": "OpenAI",
                        "ats_type": "ashby",
                        "slug": "openai",
                        "url": "https://api.ashbyhq.com/posting-api/job-board/openai?includeCompensation=true",
                        "tier": "Tier 1 - Frontier AI",
                        "domain": "AI",
                        "comp_band": "$260k-$450k",
                        "market": "US / Europe",
                        "regions": "US,Europe",
                        "career_url": "https://openai.com/careers",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    now = datetime.now(UTC)
    fresh_iso = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_iso = (now - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mid_iso = (now - timedelta(days=25)).strftime("%Y-%m-%dT%H:%M:%SZ")

    gh_payload = {
        "jobs": [
            {
                "title": "Senior Backend Engineer, Payments",
                "location": {"name": "Bengaluru, India"},
                "absolute_url": "https://boards.greenhouse.io/stripe/jobs/101",
                "first_published": fresh_iso,
                "updated_at": fresh_iso,
                "departments": [{"name": "Payments"}],
            },
            {
                "title": "Distributed Systems Engineer (Evergreen)",
                "location": {"name": "San Francisco, CA"},
                "absolute_url": "https://boards.greenhouse.io/stripe/jobs/102",
                "first_published": old_iso,
                "updated_at": fresh_iso,
                "departments": [{"name": "Infra"}],
            },
        ]
    }
    ashby_payload = {
        "jobs": [
            {
                "title": "Software Engineer, Inference Runtime",
                "location": "London, UK",
                "isRemote": True,
                "jobUrl": "https://jobs.ashbyhq.com/openai/201",
                "publishedAt": fresh_iso,
                "updatedAt": fresh_iso,
                "department": "Inference",
                "descriptionPlain": "Build high-throughput Python and Rust LLM inference systems.",
            },
            {
                "title": "Platform Security Engineer",
                "location": "San Francisco, CA",
                "isRemote": False,
                "jobUrl": "https://jobs.ashbyhq.com/openai/202",
                "publishedAt": mid_iso,
                "updatedAt": fresh_iso,
                "department": "Security",
            },
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json=gh_payload)
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json=ashby_payload)
        return httpx.Response(404)

    async def _run_crawl() -> dict:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await refresh_live_index(concurrency=4, catalog_path=cat_path, client=client)

    with TestClient(app) as client:
        # Cold-boot fallback seeded immediately on startup
        r_health_boot = client.get("/healthz")
        assert r_health_boot.status_code == 200
        assert r_health_boot.json()["mode"] == "live_index"
        assert r_health_boot.json()["active_jobs"] >= 10

        # Run mocked live ATS refresh — replaces fallback seed with real crawled jobs
        crawl_res = asyncio.run(_run_crawl())
        assert crawl_res["boards_ok"] == 2
        assert crawl_res["jobs_indexed"] == 4

        # Live stats reflect 2 FRESH, 2 GHOST (one >45d, one hidden repost 24d gap)
        live = client.get("/api/stats/live").json()
        assert live["live_jobs"] == 4
        assert live["fresh_72h_jobs"] == 2
        assert live["ghost_jobs"] == 2

        # Shared DB isolation: PATCH status in live_index is client_only and never mutates shared DB
        all_jobs = client.get("/api/jobs?freshness=&page_size=50").json()
        assert all_jobs["total"] == 4
        first_hash = all_jobs["items"][0]["job_hash"]
        r_patch = client.patch(f"/api/jobs/{first_hash}/status", json={"status": "SKIPPED"})
        assert r_patch.status_code == 200 and r_patch.json()["client_only"] is True
        assert client.get("/api/jobs?freshness=&page_size=50").json()["total"] == 4

        # Hide Ghosts removes the 2 ghost roles
        no_ghost = client.get("/api/jobs?freshness=no_ghost&page_size=50").json()
        assert no_ghost["total"] == 2
        assert all(j["freshness_tier"] != "GHOST" for j in no_ghost["items"])

        # Location filtering (India & Remote)
        assert client.get("/api/jobs?loc=india&freshness=no_ghost").json()["total"] == 1
        assert client.get("/api/jobs?loc=remote&freshness=no_ghost").json()["total"] == 1

        # /api/ghost-index leaderboard
        gi = client.get("/api/ghost-index?sort=ghost_pct").json()
        assert gi["total_companies"] == 2
        assert gi["total_open_roles"] == 4
        assert gi["overall_ghost_pct"] == 50.0
        assert all("health_grade" in row and "median_days_open" in row for row in gi["items"])

        # /api/feed.xml valid RSS 2.0 XML honoring filters
        rss = client.get("/api/feed.xml?loc=india&freshness=no_ghost", headers={"User-Agent": "Mozilla/5.0"})
        assert rss.status_code == 200
        assert "application/rss+xml" in rss.headers["content-type"]
        root = ET.fromstring(rss.text)
        assert root.tag == "rss"
        items = root.findall("./channel/item")
        assert len(items) == 1
        assert "Stripe" in (items[0].findtext("title") or "")

        # Cookieless events: real browser UA counted, bot UA & /healthz ignored
        r_bot = client.post("/api/events", json={"event": "apply"}, headers={"User-Agent": "curl/8.5"})
        assert r_bot.status_code == 200 and r_bot.json()["counted"] is False
        r_human = client.post(
            "/api/events", json={"event": "apply"}, headers={"User-Agent": "Mozilla/5.0 Safari/537.36"}
        )
        assert r_human.status_code == 200 and r_human.json()["counted"] is True
        events = client.get("/api/stats/live").json()["events"]
        assert events["applies"] == 1
        assert events["rss_fetches"] == 1

        # UI & OpenGraph SVG smoke check
        ui = client.get("/")
        assert ui.status_code == 200
        assert "Match Resume" in ui.text
        assert "Ghost Index" in ui.text
        assert "og:image" in ui.text
        og = client.get("/og-image.svg")
        assert og.status_code == 200 and "<svg" in og.text


def test_mcp_server_protocol_and_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    from jobos.mcp_server import handle_jsonrpc_message

    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "mcp_test.db"))
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    seed_demo_db()

    init_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "ghostless-mcp"

    assert handle_jsonrpc_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    list_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tool_names = {t["name"] for t in list_resp["result"]["tools"]}
    assert tool_names == {"search_fresh_jobs", "get_ghost_index", "check_company_jobs", "list_supported_ats"}

    # search_fresh_jobs
    r_search = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "search_fresh_jobs", "arguments": {"location": "india", "freshness": "hide_ghosts"}},
        }
    )
    assert r_search["result"]["isError"] is False
    search_data = json.loads(r_search["result"]["content"][0]["text"])
    assert search_data["returned"] >= 1
    assert all(j["freshness_tier"] != "GHOST" for j in search_data["jobs"])

    # get_ghost_index
    r_gi = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "get_ghost_index", "arguments": {"sort": "ghost_pct"}},
        }
    )
    gi_data = json.loads(r_gi["result"]["content"][0]["text"])
    assert gi_data["total_companies"] == 10
    assert gi_data["items"][0]["company_name"] == "Confluent"

    # check_company_jobs
    r_co = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "check_company_jobs", "arguments": {"company_name": "Stripe"}},
        }
    )
    co_data = json.loads(r_co["result"]["content"][0]["text"])
    assert co_data["company"]["name"] == "Stripe"
    assert co_data["total_returned"] == 2

    # list_supported_ats
    r_ats = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "list_supported_ats", "arguments": {}}}
    )
    ats_data = json.loads(r_ats["result"]["content"][0]["text"])
    assert ats_data["total_verified_public_boards"] >= 120
    assert "boards-api.greenhouse.io" in ats_data["allowed_ats_hosts"]

    # Unknown tool returns JSON-RPC error
    r_err = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "nonexistent_tool", "arguments": {}}}
    )
    assert "error" in r_err and r_err["error"]["code"] == -32602
