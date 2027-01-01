"""Offline cross-check only. Requires both private worker additions and their test helpers."""

from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from storage_fixtures import live_env as live_env
from test_notification_job import ORIGIN, guest, sink as sink, watch
from test_scan_job import POSTING, job as job

from jobos import db, history, inventory, live_index, notification_job, saas, seo
from jobos.saas import alerts, email, inbox, storage
from jobos.saas.config import SaasConfig
from jobos.saas.routes import Runtime

# The scanner fixture forbids both entry points. Restore only these two while
# the scanner is stopped. Its guards on real mail and background work stay on.
_run_checks = inbox.run_due_checks
_dispatch = alerts.dispatch


def _publication(store):
    with store.read_tx() as tx:
        assert tx.one("SELECT MAX(version) AS v FROM schema_migrations")["v"] == storage.SCHEMA_VERSION
        return (inventory.current(tx), tx.all("SELECT * FROM board_crawl_state ORDER BY company_slug"),
                tx.all("SELECT * FROM board_refresh_v1 ORDER BY company_slug"),
                tx.all("SELECT * FROM job_observations ORDER BY external_job_id"))


def test_shared_scanner_publication_replay_and_failure(job, sink, monkeypatch, tmp_path, record_property):
    send, calls = sink
    job.now = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=6, minutes=5)
    initial = job.now
    stamp = history._stamp(initial - timedelta(hours=1))
    job.payload = {"jobs": [
        {**POSTING, "title": "Fresh Engineer", "first_published": stamp},
        {**POSTING, "id": 2, "title": "Update Engineer", "absolute_url": "https://fixture.example.test/2",
         "updated_at": stamp},
    ]}
    first = job.run(0, 0, "published")
    assert first["end_revision"] == 1 and first["visible_jobs"] == 2
    assert job.calls == ["fixture"] and job.store._path == tmp_path / "history.db"

    def tick(label, *, add=None):
        snapshot = _publication(job.store)
        feed_calls = job.calls.copy()
        mirror = tmp_path / (label + ".db")
        with monkeypatch.context() as local, closing(storage.Database(job.store._url, public_origin=ORIGIN)) as store:
            assert store._path == job.store._path and not store.postgres and not store.email
            assert history.get_history_db() is None and not saas.RUNTIME.ready and not mirror.exists()
            state = dict(live_index.LIVE_INDEX_STATE, running=False, last_error=None, by_ats={}, inventory={"revision": 0})
            local.setattr(live_index, "LIVE_INDEX_STATE", state)
            local.setattr(seo, "LIVE_INDEX_STATE", state)
            local.setattr(seo, "_SNAPSHOT", None)
            local.setattr(seo, "_RENDERERS", None)
            local.setenv("JOBOS_DB_PATH", str(mirror))
            local.setenv("SAAS_ENABLED", "1")
            local.delenv("GHOSTLESS_SCAN_JOB")
            local.setattr(db, "REPORTS_DIR", tmp_path)
            local.setattr(live_index, "refresh_live_index", lambda **kwargs: pytest.fail("Scanner ran inside tick"))
            local.setattr(inbox, "run_due_checks", _run_checks)
            local.setattr(alerts, "dispatch", _dispatch)
            local.setattr(storage, "now", lambda: job.now + timedelta(minutes=1))
            local.setattr(alerts, "now", storage.now)
            local.setattr(history, "_db", store)
            config = SaasConfig("https://issuer.invalid", "fixture", "", ORIGIN, store._url)
            local.setattr(saas, "RUNTIME", Runtime(config=config, db=store, provider=object()))
            store.email = email.Config("memory", "fixture@example.invalid")
            if add:
                watch(store, add)
                guest(store, add + "-guest")
            result = notification_job.run_once(enabled=True, sender=send)
            assert mirror.exists() and state["inventory"]["revision"] == snapshot[0]["revision"]
        assert snapshot == _publication(job.store) and feed_calls == job.calls
        assert history.get_history_db() is None and not saas.RUNTIME.ready
        return result

    good = tick("good", add="first")
    assert good["outcome"] == "evaluated" and good["revision"] == 1
    assert good["checked"] == good["guest_attempts"] == good["scout_attempts"] == 1
    assert calls == [("scout", {"Fresh", "Update"}), ("guest", {"Fresh"})]
    record_property("first_revision", good["revision"])
    record_property("first_memory_attempts", len(calls))
    with job.store.read_tx() as tx:
        inbox_rows = tx.one("SELECT COUNT(*) AS n FROM inbox_items")["n"]
        guest_marks = tx.one("SELECT COUNT(*) AS n FROM email_alert_sent")["n"]
        assert inbox_rows == 2 and guest_marks == 1
        record_property("inbox_rows", inbox_rows)
        record_property("guest_marks", guest_marks)

    job.now += timedelta(minutes=30)
    assert job.run(0, 10, "reconciliation_required")["start_revision"] == 1 and not job.calls
    again = tick("again")
    assert again["revision"] == 1 and again["checked"] == again["guest_attempts"] == again["scout_attempts"] == 0
    assert len(calls) == 2
    record_property("unchanged_memory_attempts", again["guest_attempts"] + again["scout_attempts"])

    job.now = initial + timedelta(hours=6)
    job.payload = {"jobs": [], "meta": {"total": 2}}
    failed = job.run(1, 4, "committed_degraded")
    assert failed["end_revision"] == 2 and failed["visible_jobs"] == 2 and failed["scan"]["failed"] == 1
    assert job.calls == ["fixture", "fixture"]
    degraded = tick("degraded", add="later")
    assert degraded == {"outcome": "withheld"} and len(calls) == 2
    record_property("degraded_revision", failed["end_revision"])
    record_property("degraded_outcome", degraded["outcome"])
    record_property("retained", failed["visible_jobs"])
    with job.store.read_tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM job_observations WHERE disappeared_at IS NULL AND last_seen_at=?",
                      (history._stamp(initial),))["n"] == 2
        assert tx.one("SELECT COUNT(*) AS n FROM inbox_items")["n"] == 2
        assert tx.one("SELECT COUNT(*) AS n FROM email_alert_sent")["n"] == 1
        assert tx.one("SELECT last_checked_at FROM scouts WHERE account_id='later'")["last_checked_at"] == (
            storage.iso(job.now + timedelta(minutes=1) - timedelta(hours=2)))
