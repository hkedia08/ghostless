"""Guest CLI state transitions using isolated synthetic storage."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing

import pytest
import uvicorn
from fastapi.testclient import TestClient

from jobos import analytics, cli, db, demo_seed, doctor, live_index, server


@pytest.fixture(autouse=True)
def isolated_cli(tmp_path, monkeypatch):
    for key in ("DATABASE_URL", "GHOSTLESS_HISTORY_DATABASE_URL", "SAAS_DATABASE_URL", "SAAS_PUBLIC_ORIGIN",
                "GHOSTLESS_PROXY_SECRET", "BILLING_ENABLED", "EMAIL_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SAAS_ENABLED", "0")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://testserver")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "0")
    monkeypatch.setenv("JOBOS_DEMO", "0")
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "base.db"))
    monkeypatch.setenv("JOBOS_DEMO_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "state" / "jobos.db")
    monkeypatch.setattr(db, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(doctor, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(doctor, "MASTER_XLSX", tmp_path / "state" / "master_companies.xlsx", raising=False)


def _cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["ghostless", *args])
    cli.main()


def test_demo_rebuilds_legacy_template_and_preserves_returning_session(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBOS_DEMO", "1")
    template = tmp_path / "sessions" / "_template.db"
    with monkeypatch.context() as old:
        old.setenv("JOBOS_DB_PATH", str(template))
        demo_seed.seed_demo_db()
        with closing(db.get_conn()) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("ALTER TABLE jobs DROP COLUMN age_floor_since")
            saved = conn.execute("SELECT job_hash FROM jobs ORDER BY job_hash LIMIT 1").fetchone()[0]
    sid = "a" * 32
    visitor = template.with_name(f"{sid}.db")
    shutil.copyfile(template, visitor)
    with closing(sqlite3.connect(visitor)) as conn, conn:
        conn.execute("UPDATE jobs SET status='SAVED' WHERE job_hash=?", (saved,))

    with TestClient(server.app, raise_server_exceptions=False) as client:
        fresh = client.get("/api/jobs")
        assert fresh.status_code == 200
        assert fresh.json()["mode"] == "demo" and saved in {job["job_hash"] for job in fresh.json()["items"]}
        client.cookies.clear()
        client.cookies.set("ghostless_demo_sid", sid)
        returning = client.get("/api/jobs?status=SAVED")
        assert returning.status_code == 200
        assert [job["job_hash"] for job in returning.json()["items"]] == [saved]


def test_failed_demo_seed_cleans_staging_and_restores_path(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBOS_DEMO", "1")
    original = db.active_db_path()

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic seed failure")

    monkeypatch.setattr(demo_seed, "score_job", fail)
    with pytest.raises(RuntimeError, match="synthetic seed failure"):
        server._ensure_demo_template()
    assert db.active_db_path() == original
    assert not list((tmp_path / "sessions").glob("_template*"))


def test_init_and_doctor_flag_missing_personal_workbook(tmp_path, monkeypatch, capsys):
    profile_dir = tmp_path / "jobos"
    profile_dir.mkdir()
    (profile_dir / "profile.example.json").write_text("{}", encoding="utf-8")
    _cli(monkeypatch, "init")
    capsys.readouterr()
    with pytest.raises(SystemExit, match="1"):
        _cli(monkeypatch, "doctor", "--json")
    report = json.loads(capsys.readouterr().out)
    assert not report["ok"] and not report["scan_ready"]
    check = next(item for item in report["checks"] if item["name"] == "workbook")
    assert check["status"] == "FAIL" and "JOBOS_MASTER_XLSX" in check["detail"]
    assert not (tmp_path / "state" / "master_companies.xlsx").exists()
    with pytest.raises(SystemExit, match="1"):
        _cli(monkeypatch, "doctor")
    assert "Status: ACTION REQUIRED" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["scan", "discover", "run", "daemon"])
def test_personal_commands_stop_before_sync_without_workbook(command, monkeypatch, capsys):
    monkeypatch.setattr(cli, "init_db", lambda: pytest.fail("must stop before initialization or scanning"))
    with pytest.raises(SystemExit, match="1"):
        _cli(monkeypatch, command)
    assert "JOBOS_MASTER_XLSX" in capsys.readouterr().err


def test_metrics_report_reads_default_live_history_in_new_process(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBOS_DB_PATH")
    monkeypatch.delenv("JOBOS_LIVE_INDEX")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(live_index, "load_public_catalog", lambda *args: [])
    # Capture the environment before `live` sets any process-local defaults.
    env = dict(os.environ, TMPDIR=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path))

    def serve(*args, **kwargs):
        with TestClient(server.app):
            analytics.buffer.record("saved_search")

    monkeypatch.setattr(uvicorn, "run", serve)
    _cli(monkeypatch, "live")
    # Isolate the checkout fallback too, so an unrelated local history can never satisfy this test.
    script = """
from pathlib import Path
from tempfile import gettempdir
from jobos import cli, db
db.DB_PATH = Path(gettempdir()) / "state" / "jobos.db"
cli.main()
"""
    result = subprocess.run([sys.executable, "-c", script, "metrics-report", "--json"], env=env,
                            capture_output=True, text=True, check=True, timeout=30)
    assert json.loads(result.stdout)["summary"]["saved_search_events"] == 1

    missing = tmp_path / "not-initialized"
    monkeypatch.setenv("JOBOS_DB_PATH", str(missing / "index.db"))
    with pytest.raises(SystemExit, match="1"):
        _cli(monkeypatch, "metrics-report", "--json")
    assert not missing.exists()
