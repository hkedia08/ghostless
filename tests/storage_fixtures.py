"""Portable persistence tests. Only use SAAS_TEST_POSTGRES_URL for a throwaway database."""

import os
from pathlib import Path

import pytest

from jobos.saas.storage import Database


@pytest.fixture(params=["sqlite", "postgres"])
def empty_db(request, tmp_path: Path, monkeypatch):
    monkeypatch.delenv("BILLING_ENABLED", raising=False)
    monkeypatch.delenv("EMAIL_PROVIDER", raising=False)
    if request.param == "postgres":
        url = os.environ.get("SAAS_TEST_POSTGRES_URL")
        if not url:
            pytest.skip("set SAAS_TEST_POSTGRES_URL to a disposable Postgres database to run this case")
    else:
        url = "sqlite:///" + str(tmp_path / "contract.db")
    database = Database(url)
    try:
        if database.postgres:
            with database.tx() as tx:
                for table in ("outcome_reports_v1", "outcome_slots_v1",
                              "company_request_votes", "company_requests", "analytics_daily_salts", "funnel_daily_visitors",
                              "funnel_query_daily", "funnel_daily_rollups", "company_daily_metrics", "job_observations",
                              "crawl_pauses_v1", "board_refresh_v1", "board_crawl_state", "public_daily_events",
                              "discovered_boards", "digest_roles_v1", "email_alert_sent", "email_alerts",
                              "alert_deliveries", "digest_deliveries", "billing_events", "subscriptions", "feedback",
                              "action_counts", "activity_days", "tracked_roles", "inbox_items", "scout_seen", "scouts",
                              "profiles", "login_states", "sessions", "accounts", "schema_migrations"):
                    tx.run(f"DROP TABLE IF EXISTS {table} CASCADE")
        yield database
    finally:
        database.close()


@pytest.fixture
def live_env(tmp_path, monkeypatch):
    for key in ("GHOSTLESS_ADMIN_TOKEN", "DATABASE_URL", "SAAS_PUBLIC_ORIGIN", "GHOSTLESS_PROXY_SECRET", "TRUSTED_PROXY_HOPS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "index.db"))
    monkeypatch.setenv("GHOSTLESS_HISTORY_DATABASE_URL", "sqlite:///" + str(tmp_path / "history.db"))
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_DEMO", "0")
    monkeypatch.setenv("SAAS_ENABLED", "0")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://testserver")
    yield
