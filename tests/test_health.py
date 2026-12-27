"""Offline readiness transitions against disposable SQLite stores."""

import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from jobos import live_index as live, seo, server
from jobos.saas.storage import SCHEMA_VERSION
from storage_fixtures import live_env as live_env

BOARD = {"name": "Fixture Board", "ats_type": "lever", "slug": "fixture", "url": "https://fixture.test/board"}
ROLE = {"title": "Software Engineer", "url": "https://fixture.test/role"}


@pytest.fixture
def publication(live_env, monkeypatch):
    monkeypatch.setenv("JOBOS_REFRESH_HOURS", "6")
    monkeypatch.setattr(live, "load_public_catalog", lambda *args: [BOARD])
    for key, value in {"running": False, "last_error": None, "boards_err": 0, "boards_ok": 0}.items():
        monkeypatch.setitem(live.LIVE_INDEX_STATE, key, value)
    state = server._public_index_state
    inventory = {"revision": 1, "last_successful_check_at": datetime.now(UTC).isoformat(), "synchronized": True}
    monkeypatch.setattr(server, "_public_index_state", lambda: {**state(), "inventory": inventory})
    return inventory


def _publish():
    live._persist_batch_results([(BOARD, [ROLE], True)])
    assert seo.rebuild_seo_snapshot().total_jobs == 1


def test_cold_refresh_last_good_failure_and_recovery(publication, monkeypatch):
    with TestClient(server.app) as client:
        for running, status in ((False, "unavailable"), (True, "warming")):
            monkeypatch.setitem(live.LIVE_INDEX_STATE, "running", running)
            assert client.get("/livez").json() == {"ok": True}
            assert client.get("/readyz").status_code == 503
            health = client.get("/healthz").json()
            assert not health["ok"] and not health["ready"] and health["status"] == status
            assert "inventory_empty" in health["issues"]

        _publish()
        assert client.get("/readyz").status_code == 200
        assert client.get("/healthz").json()["status"] == "refreshing"
        from jobos import __version__
        from jobos.http_policy import asset_version
        assert client.get("/healthz").json()["release"] == {"version": __version__, "assets": asset_version()}
        monkeypatch.setitem(live.LIVE_INDEX_STATE, "running", False)
        monkeypatch.setitem(live.LIVE_INDEX_STATE, "last_error", "private-upstream-error")
        publication["synchronized"] = False
        for path in ("/readyz", "/healthz"):
            response = client.get(path)
            data = response.json()
            assert response.status_code == 200 and data["ready"] and not data["ok"]
            assert data["status"] == "degraded"
            assert {"refresh_failed", "inventory_unsynchronized"} <= set(data["issues"])
            assert "private-" not in response.text and "fixture.test" not in response.text
            assert response.headers["cache-control"] == "no-store"
        assert client.get("/api/jobs").json()["total"] == 1
        monkeypatch.setitem(live.LIVE_INDEX_STATE, "last_error", None)
        publication.update(revision=2, synchronized=True)
        assert client.get("/readyz").json()["ok"]
        assert client.get("/healthz").json()["status"] == "healthy"


def test_stale_or_unknown_revision_and_failed_attempt_cannot_claim_freshness(publication, monkeypatch):
    with TestClient(server.app) as client:
        _publish()
        now = datetime.now(UTC)
        publication["last_successful_check_at"] = (now - timedelta(hours=12)).isoformat()
        assert "inventory_stale" in client.get("/readyz").json()["issues"]
        publication.clear()
        health = client.get("/healthz").json()
        assert "inventory_unsynchronized" in health["issues"] and health["last_successful_check_age_seconds"] is None
        publication.update(revision=0, last_successful_check_at=now.isoformat(), synchronized=True)
        assert "inventory_unsynchronized" in client.get("/readyz").json()["issues"]
        publication.update(revision=2, last_successful_check_at=(now + timedelta(hours=1)).isoformat(), synchronized=True)
        assert "inventory_age_unknown" in client.get("/readyz").json()["issues"]
        publication["last_successful_check_at"] = now.isoformat()
        with monkeypatch.context() as scoped:
            scoped.setattr(live, "utc_now", lambda: (now - timedelta(days=1)).isoformat())
            _publish()
        assert "inventory_stale" in client.get("/healthz").json()["issues"]
        live._persist_batch_results([(BOARD, [], False)])
        seo.rebuild_seo_snapshot()
        monkeypatch.setitem(live.LIVE_INDEX_STATE, "boards_err", 1)
        health = client.get("/healthz").json()
        assert health["source_age_seconds"] is None and health["active_jobs"] == 1
        assert not health["ok"] and health["ready"] and "board_errors" in health["issues"]
        _publish()
        monkeypatch.setitem(live.LIVE_INDEX_STATE, "boards_err", 0)
        assert client.get("/healthz").json()["ok"]


def test_newer_configured_accounts_schema_blocks_readiness_not_guests(publication, tmp_path, monkeypatch):
    path = tmp_path / "private-account-store.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_migrations VALUES (?, 'fixture')", (SCHEMA_VERSION + 1,))
    monkeypatch.setenv("SAAS_ENABLED", "1")
    monkeypatch.setenv("SAAS_PUBLIC_ORIGIN", "https://testserver")
    monkeypatch.setenv("SAAS_DATABASE_URL", "sqlite:///" + str(path))
    monkeypatch.setenv("SAAS_OIDC_ISSUER", "https://private-issuer.test")
    monkeypatch.setenv("SAAS_OIDC_CLIENT_ID", "private-id")
    monkeypatch.setenv("SAAS_OIDC_CLIENT_SECRET", "private-fixture")
    monkeypatch.setitem(sys.modules, "jobos.saas.oidc", SimpleNamespace(Provider=pytest.fail))
    with TestClient(server.app) as client:
        _publish()
        assert client.get("/livez").status_code == 200
        assert client.get("/api/jobs").json()["total"] == 1
        assert not client.get("/api/account").json()["enabled"]
        for path_name in ("/readyz", "/healthz"):
            response = client.get(path_name)
            assert response.status_code == 503 and response.json()["issues"] == ["accounts_unavailable"]
            assert not response.json()["ready"] and "private-" not in response.text
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT version FROM schema_migrations").fetchall() == [(SCHEMA_VERSION + 1,)]


def test_local_storage_loss_and_recovery_do_not_require_inventory(live_env, tmp_path, monkeypatch):
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "0")
    with TestClient(server.app) as client:
        with monkeypatch.context() as scoped:
            scoped.setenv("JOBOS_DB_PATH", str(tmp_path / "private-missing" / "index.db"))
            assert client.get("/livez").status_code == 200
            for path in ("/readyz", "/healthz"):
                response = client.get(path)
                assert response.status_code == 503 and response.json()["issues"] == ["storage_unavailable"]
                assert "private-" not in response.text
            server.init_db()
            assert client.get("/readyz").json()["ok"]
        assert client.get("/healthz").json()["accounts"] == "disabled"
