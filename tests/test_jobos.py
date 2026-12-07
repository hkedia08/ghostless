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
        company, "Senior Backend Software Engineer", "San Francisco, California, USA", "greenhouse", age_days=0, prefs={}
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
        def __enter__(self): return self
        def __exit__(self, *a): return None

    def _opener(req, timeout=4.0):
        sent_payloads.append(json.loads(req.data.decode("utf-8")))
        return _Resp()

    res = send_hot_jobs_alert(
        [{"company_name": "Stripe", "title": "Backend SWE", "location": "Bengaluru", "fit_score": 92, "url": "https://stripe.com/jobs/1"}],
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
