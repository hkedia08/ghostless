"""Synthetic Workspace sessions and employers; use only the disposable storage contract."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from jobos import live_index, saas
from jobos.saas import data, outcome_insights, storage
from jobos.saas.config import SaasConfig
from jobos.saas.routes import RUNTIME
from storage_fixtures import empty_db as empty_db

ORIGIN = "https://localhost"
ISSUER = "https://issuer.test"
PATH = "/api/me/outcome-insights"
DECEMBER = datetime(2026, 12, 28, tzinfo=UTC)
SHARE = {"action": "share", "notice": "first-interview-invitation-v1", "consent": True,
         "month": "2026-12", "company": "fable-labs", "wait": "week"}
WITHDRAW = {"action": "withdraw", "month": "2026-12"}


@pytest.fixture
def workspace(empty_db, monkeypatch):
    def account_clock():
        return DECEMBER - timedelta(days=8)

    monkeypatch.setattr(storage, "now", account_clock)
    monkeypatch.setattr(data, "now", account_clock)
    monkeypatch.setattr(outcome_insights, "now", lambda: DECEMBER)
    monkeypatch.setattr(live_index, "load_public_catalog", lambda: [
        {"name": "Fable Labs"}, {"name": "Mock Co"}, {"name": "Ambiguous!"}, {"name": "Ambiguous"},
    ])
    monkeypatch.delenv("SAAS_OUTCOME_INSIGHTS", raising=False)
    empty_db.public_origin = ORIGIN
    empty_db.migrate()
    monkeypatch.setattr(RUNTIME, "config", SaasConfig(ISSUER, "fixture", "fixture", ORIGIN, empty_db._url))
    monkeypatch.setattr(RUNTIME, "db", empty_db)
    monkeypatch.setattr(RUNTIME, "provider", object())
    monkeypatch.setattr(RUNTIME, "attempts", {})
    app = FastAPI()
    app.state.export_lanes = {"free": anyio.CapacityLimiter(2)}
    saas.install(app)
    with TestClient(app, base_url=ORIGIN) as client:
        yield client


@pytest.fixture
def pilot(workspace, empty_db, monkeypatch):
    monkeypatch.setenv("SAAS_OUTCOME_INSIGHTS", "1")
    empty_db.migrate()
    return workspace


def _headers(subject, issuer=ISSUER):
    login = data.sign_in(RUNTIME.db, issuer, subject)
    session = data.load_session(RUNTIME.db, login["token"])
    return {"Cookie": f"{RUNTIME.config.session_cookie}={login['token']}", "Origin": ORIGIN,
            "X-CSRF-Token": session["csrf_token"]}


def test_dark_on_public_origins_and_no_import_on_enable(workspace, empty_db, monkeypatch):
    headers = _headers("legacy")
    owner = data.sign_in(empty_db, ISSUER, "legacy")["account_id"]
    data.update_profile(empty_db, owner, 1, {"metrics_opt_in": True})
    data.put_tracked(empty_db, owner, "role", None, "INTERVIEWING", "private-marker",
                     {"company_name": "Fable Labs", "title": "Engineer", "url": "https://listing.test/job"})
    for origin, flag in [(ORIGIN, None), (ORIGIN, "true"), ("https://public.example.test", "1")]:
        empty_db.public_origin = origin
        if flag:
            monkeypatch.setenv("SAAS_OUTCOME_INSIGHTS", flag)
        empty_db.migrate()
        assert empty_db.outcomes is None
        assert "outcome_insights" not in workspace.get("/api/account", headers=headers).json()
        assert workspace.get(PATH, headers=headers).status_code == 404
        assert workspace.post(PATH, headers=headers, json=SHARE).status_code == 404

    empty_db.public_origin = ORIGIN
    empty_db.migrate()
    empty_db.migrate()
    assert workspace.get("/api/account", headers=headers).json()["outcome_insights"] is True
    response = workspace.get(PATH, headers=headers)
    assert "private-marker" not in response.text and response.json()["shared_months"] == []
    assert response.json()["form"]["companies"] == {"fable-labs": "Fable Labs", "mock-co": "Mock Co"}
    assert data.export_account(empty_db, owner)["outcome_reports"] == []


def test_only_authenticated_explicit_fixed_choices(pilot, empty_db, monkeypatch, caplog):
    assert "outcome_insights" not in pilot.get("/api/account").json()
    assert pilot.get(PATH).status_code == pilot.post(PATH, json=SHARE).status_code == 401
    headers = _headers("applicant")
    assert pilot.get(PATH, headers=headers).headers["cache-control"] == "no-store"
    assert pilot.get(PATH, headers={**headers, "Host": "other.test"}).status_code == 401
    assert pilot.get(PATH + "?company=fable-labs", headers=headers).status_code == 422
    for body in (SHARE, WITHDRAW):
        for invalid in ({"Origin": ""}, {"Origin": "https://other.test"}, {"X-CSRF-Token": ""}):
            assert pilot.post(PATH, headers={**headers, **invalid}, json=body).status_code == 403
    with monkeypatch.context() as fresh:
        fresh.setattr(outcome_insights, "now", lambda: DECEMBER - timedelta(days=2))
        assert "form" not in pilot.get(PATH, headers=headers).json()
        assert pilot.post(PATH, headers=headers, json=SHARE).status_code == 403
    for changes in ({"consent": False}, {"consent": 1}, {"consent": "true"}, {"notice": "old"},
                    {"month": "2026-11"}, {"month": "2027-01"}, {"company": "ambiguous"}, {"company": []},
                    {"company": "https://private-marker.test"}, {"wait": "no_reply"}, {"note": "private-marker"},
                    {"account_id": "private-marker"}, {"action": "withdraw"}):
        RUNTIME.reset_limits()
        response = pilot.post(PATH, headers=headers, json={**SHARE, **changes})
        assert response.status_code == 422 and "private-marker" not in response.text
    missing = {k: v for k, v in SHARE.items() if k != "consent"}
    assert pilot.post(PATH, headers=headers, json=missing).status_code == 422
    raw = {**headers, "Content-Type": "application/json"}
    duplicate = '{"consent":false,' + json.dumps(SHARE)[1:]
    assert pilot.post(PATH, headers=raw, content=duplicate).status_code == 422
    assert pilot.post(PATH, headers=raw, content=b" " * 513).status_code == 413
    assert "private-marker" not in caplog.text
    with empty_db.read_tx() as tx:
        assert tx.all("SELECT * FROM outcome_reports_v1") == tx.all("SELECT * FROM outcome_slots_v1") == []


def test_one_slot_per_account_and_withdrawal_after_shutdown(pilot, empty_db, monkeypatch):
    first, second, other = _headers("one"), _headers("one"), _headers("other")
    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(lambda h: pilot.post(PATH, headers=h, json=SHARE).status_code, (first, second)))
    assert sorted(codes) == [201, 429]
    for _ in range(3):
        assert pilot.post(PATH, headers=second, json={**SHARE, "company": "mock-co"}).status_code == 429
    assert pilot.post(PATH, headers=first, json=SHARE).headers["retry-after"] == "60"
    assert pilot.post(PATH, headers=other, json=WITHDRAW).status_code == 404
    assert pilot.get("/api/me/export", headers=other).json()["outcome_reports"] == []
    assert pilot.get("/api/me/export", headers=first).json()["outcome_reports"] == [
        {"month": "2026-12", "company_slug": "fable-labs", "wait_band": "week", "consent": SHARE["notice"]}
    ]
    monkeypatch.delenv("SAAS_OUTCOME_INSIGHTS")
    empty_db.migrate()
    assert "outcome_insights" not in pilot.get("/api/account", headers=other).json()
    assert pilot.get("/api/account", headers=second).json()["outcome_insights"]
    assert pilot.get(PATH, headers=first).json() == {"collecting": False, "shared_months": ["2026-12"]}
    assert pilot.post(PATH, headers=other, json=SHARE).status_code == 404
    assert pilot.post(PATH, headers=second, json=WITHDRAW).status_code == 200
    assert pilot.get(PATH, headers=first).status_code == 404
    exported = pilot.get("/api/me/export", headers=first).json()
    assert exported["outcome_reports"] == [] and exported["outcome_quota_months"] == ["2026-12"]
    monkeypatch.setenv("SAAS_OUTCOME_INSIGHTS", "1")
    empty_db.migrate()
    RUNTIME.reset_limits()
    assert pilot.post(PATH, headers=first, json=SHARE).status_code == 429
    assert pilot.post("/api/me/delete", headers=first, json={"confirm": "delete my ghostless data"}).status_code == 200
    with empty_db.read_tx() as tx:
        assert not tx.all("SELECT * FROM outcome_slots_v1")


def test_closed_disjoint_cells_no_totals_or_tiny_complements(pilot, empty_db, monkeypatch):
    def contribute(name, *, issuer=ISSUER, **changes):
        headers = _headers(name, issuer)
        assert pilot.post(PATH, headers=headers, json={**SHARE, **changes}).status_code == 201
        return headers

    viewer = _headers("reader")
    invited = [contribute(f"early-{i}") for i in range(10)]
    late = contribute("late", wait="later")
    for i in range(9):
        contribute(f"other-{i}", company="mock-co")
    contribute("split", company="mock-co", wait="month")
    outsider = contribute("issuer", issuer="https://other.test", company="mock-co")
    assert pilot.get(PATH, headers=viewer).json()["items"] == []
    monkeypatch.setattr(outcome_insights, "now", lambda: datetime(2027, 1, 1, tzinfo=UTC))
    result = pilot.get(PATH, headers=viewer).json()
    assert result["window_utc"] == "2026-12" and "unverified" in result["limitations"]
    assert result["items"] == [{"company": "Fable Labs", "accounts": "10 to 19", "wait": "0 to 7 days"}]
    assert result["shared_months"] == [] and pilot.get(PATH, headers=outsider).json()["items"] == []
    assert pilot.post(PATH, headers=late, json=WITHDRAW).status_code == 200
    assert pilot.get(PATH, headers=viewer).json() == result
    assert pilot.post(PATH, headers=invited[0], json=WITHDRAW).status_code == 200
    assert pilot.get(PATH, headers=viewer).json()["items"] == []
    assert pilot.post(PATH, headers=invited[0], json=SHARE).status_code == 422
    contribute("early-0", month="2027-01")
    assert pilot.get(PATH, headers=viewer).json()["items"] == []
    assert pilot.post("/api/me/delete", headers=invited[1], json={"confirm": "delete my ghostless data"}).status_code == 200
    with empty_db.read_tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM outcome_reports_v1 WHERE company_slug='fable-labs' AND month='2026-12'")["n"] == 8
    monkeypatch.setattr(outcome_insights, "now", lambda: datetime(2027, 2, 1, tzinfo=UTC))
    contribute("next", month="2027-02")
    with empty_db.read_tx() as tx:
        assert not tx.all("SELECT 1 FROM outcome_slots_v1 WHERE month='2026-12'")
        assert not tx.all("SELECT 1 FROM outcome_reports_v1 WHERE month='2026-12'")
