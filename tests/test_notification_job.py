"""One-pass notification checks against synthetic SQLite publications; no provider or app startup."""

from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from jobos import db, history, inventory, live_index, notification_job, saas, scout, seo
from jobos.saas import billing, data, email, storage
from jobos.saas.config import SaasConfig
from jobos.saas.routes import Runtime

ORIGIN = "https://worker.invalid"
BOARDS = [{"name": name, "slug": name.lower(), "ats_type": ats, "url": f"https://{name.lower()}.invalid/feed"}
          for name, ats in (("Fixture", "lever"), ("Failed", "lever"), ("Partial", "smartrecruiters"))]


@pytest.fixture
def worker(tmp_path, monkeypatch):
    path = tmp_path / "worker.db"
    url = "sqlite:///" + str(tmp_path / "v7.db")
    for key in ("EMAIL_PROVIDER", "EMAIL_FROM", "BILLING_ENABLED", "SAAS_OUTCOME_INSIGHTS", "DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in {"JOBOS_DB_PATH": str(path), "JOBOS_LIVE_INDEX": "1", "JOBOS_DEMO": "0",
                       "JOBOS_DISABLE_SCHEDULER": "1", "SAAS_ENABLED": "1", "PUBLIC_BASE_URL": ORIGIN,
                       "JOBOS_REFRESH_HOURS": "6"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(db, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(live_index, "load_public_catalog", lambda *_: BOARDS)
    state = {**live_index.LIVE_INDEX_STATE, "running": False, "last_error": None, "last_finished_at": None,
             "inventory": {"revision": 0, "synchronized": False}}
    monkeypatch.setattr(live_index, "LIVE_INDEX_STATE", state)
    monkeypatch.setattr(seo, "LIVE_INDEX_STATE", state)
    monkeypatch.setattr(seo, "_SNAPSHOT", None)
    monkeypatch.setattr(seo, "_RENDERERS", None)

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected scanner, sender, or background operation")

    monkeypatch.setattr(live_index, "refresh_live_index", forbidden)
    monkeypatch.setattr(saas, "start_background", forbidden)
    monkeypatch.setattr(email, "send", forbidden)
    monkeypatch.setattr(email, "_smtp", forbidden)
    monkeypatch.setattr(email, "_acs", forbidden)
    with closing(storage.Database(url, public_origin=ORIGIN)) as store:
        assert not store.postgres and not store.email and store.migrate() == 7
        store.email = email.Config("memory", "fixture@example.invalid")
        config = SaasConfig("https://issuer.invalid", "fixture", "", ORIGIN, url)
        monkeypatch.setattr(saas, "RUNTIME", Runtime(config=config, db=store, provider=object()))
        monkeypatch.setattr(history, "_db", store)
        yield store


def publish(store, *, age=1, sweep=None, marker=True, peers=False, titles=("Fresh",)):
    checked = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=age)
    stamp = history._stamp(checked)
    sweep_at = history._stamp(checked - timedelta(minutes=sweep or 0))

    def posting(name):
        return {"title": name + " Engineer", "location": "Pune", "external_job_id": name,
                "url": f"https://jobs.invalid/{name}", "updated_at": stamp,
                "first_published_at": "" if name == "Update" else
                history._stamp(checked - timedelta(hours=73 if name == "Older" else 1))}

    # The worker gets a separate, initially empty mirror, not the publisher's SQLite rows.
    token = db.set_session_db_path(db.active_db_path().with_name("writer.db"))
    try:
        live_index.initialize_public_index(BOARDS)
        batch = [({**BOARDS[0], "_sweep_at": sweep_at}, [posting(t) for t in titles], True)]
        with closing(db.get_conn()) as conn, conn, store.tx() as tx:
            conn.execute("BEGIN")
            if peers:
                earlier = [(BOARDS[1], [posting("Failed")], True)]
                live_index._persist_batch_results(earlier, connection=conn, checked_at=stamp)
                history.sync_board_batch_to_history(store, earlier, conn, tx, now=checked)
                batch.extend([({**BOARDS[1], "_sweep_at": sweep_at}, [], False),
                              ({**BOARDS[2], "_sweep_at": sweep_at, "truncated": True}, [posting("Partial")], True)])
            live_index._persist_batch_results(batch, connection=conn, checked_at=stamp)
            history.sync_board_batch_to_history(store, batch, conn, tx, now=checked)
            if marker:
                inventory.publish(tx)
    finally:
        db.reset_session_db_path(token)


def watch(store, key="a", *, baseline=True, mail=True):
    ts = storage.iso_now(-timedelta(hours=2))
    with store.tx() as tx:
        tx.run("INSERT INTO accounts VALUES (?, 'ghostless','synthetic',?,?,?)", (key, key, ts, ts))
        tx.run("INSERT INTO profiles(account_id,updated_at,notification_email,notification_email_verified_at)"
               " VALUES (?,?,?,?)", (key, ts, key + "@example.invalid", ts))
    data.update_profile(store, key, 1, {"inbox_enabled": True, "email_alerts_enabled": mail})
    data.create_scout(store, key, {"required": "engineer", "freshness": "all"})
    if baseline:
        with store.tx() as tx:
            tx.run("UPDATE scouts SET baseline_done=1,last_checked_at=?,last_status='ok' WHERE account_id=?", (ts, key))


def guest(store, key="guest", *, verified=True, age=1):
    address = key + "@example.invalid"
    ts = storage.iso_now(-timedelta(hours=age))
    with store.tx() as tx:
        tx.run("INSERT INTO email_alerts(id,email,email_hash,scope_type,scope_value,verified_at,"
               "unsub_token_hash,created_at,recipient_hash) VALUES (?,?,?,'query','engineer',?,?,?,?)",
               (key, address, data.token_hash(address), ts if verified else None, data.token_hash(key), ts,
                email.canonical_email_hash(address)))


def count(store, table):
    with store.read_tx() as tx:
        return tx.one(f"SELECT COUNT(*) AS n FROM {table}")["n"]


@pytest.fixture
def sink():
    calls = []

    def capture(cfg, to, subject, text, **kwargs):
        if cfg.provider != "memory" or not to.endswith("@example.invalid"):
            pytest.fail("Unexpected transport")
        labels = {name for name in ("Fresh", "Older", "Update", "Failed", "Partial") if name + " Engineer" in text}
        calls.append(("guest" if "unsubscribe" in kwargs else "scout", labels))

    return capture, calls


def test_no_auto_activation_or_unbound_account_runtime(worker, sink, monkeypatch):
    send, calls = sink
    guest(worker)
    assert notification_job.run_once(sender=send)["outcome"] == "disabled"
    assert notification_job.run_once(enabled=True)["outcome"] == "sender_required"

    async def async_sink(*args, **kwargs):
        pytest.fail("Only synchronous transports are supported")

    assert notification_job.run_once(enabled=True, sender=async_sink)["outcome"] == "sender_required"
    for value in (0, True, 11):
        with pytest.raises(ValueError):
            notification_job.run_once(enabled=True, sender=send, batch_size=value)
    for target, key in ((saas.RUNTIME, "provider"), (history, "_db")):
        with monkeypatch.context() as scoped:
            scoped.setattr(target, key, None)
            assert notification_job.run_once(enabled=True, sender=send)["outcome"] == "runtime_unavailable"
    for key, value in (("JOBOS_DISABLE_SCHEDULER", "0"), ("JOBOS_DEMO", "1"), ("JOBOS_DB_PATH", str(worker._path))):
        with monkeypatch.context() as scoped:
            scoped.setenv(key, value)
            assert notification_job.run_once(enabled=True, sender=send)["outcome"] == "runtime_unavailable"
    assert not db.active_db_path().exists() and not calls


def test_oidc_pins_must_match_the_ready_runtime(worker, sink, monkeypatch):
    send, calls = sink
    for issuer, client in (("https://issuer.invalid", None), ("https://issuer.invalid/", "fixture"),
                           ("https://issuer.invalid", "")):
        with monkeypatch.context() as env:
            env.setenv("SAAS_EXPECTED_OIDC_ISSUER", issuer)
            if client is not None:
                env.setenv("SAAS_EXPECTED_OIDC_CLIENT_ID", client)
            assert notification_job.run_once(enabled=True, sender=send)["outcome"] == "runtime_unavailable"
    monkeypatch.setenv("SAAS_EXPECTED_OIDC_ISSUER", "https://issuer.invalid")
    monkeypatch.setenv("SAAS_EXPECTED_OIDC_CLIENT_ID", "fixture")
    assert notification_job.run_once(enabled=True, sender=send)["outcome"] == "idle"
    assert not db.active_db_path().exists() and not calls


def test_prefilter_skips_hydration_but_does_not_skip_cleanup(worker, sink):
    send, calls = sink
    guest(worker, verified=False)
    watch(worker, baseline=False)
    data.update_profile(worker, "a", 2, {"inbox_enabled": False})
    assert notification_job.run_once(enabled=True, sender=send)["outcome"] == "idle"
    assert not db.active_db_path().exists()
    guest(worker, "expired", verified=False, age=25)
    publish(worker)
    assert notification_job.run_once(enabled=True, sender=send)["outcome"] == "evaluated"
    assert count(worker, "email_alerts") == 1 and not count(worker, "scout_seen") and not calls


def test_expired_digest_roles_alone_trigger_cleanup(worker, sink):
    send, calls = sink
    with worker.tx() as tx:
        tx.run("INSERT INTO digest_roles_v1(role_key,sent_at) VALUES ('fresh',?)",
               (storage.iso_now(-email.DIGEST_RETENTION + timedelta(hours=1)),))
    assert notification_job.run_once(enabled=True, sender=send)["outcome"] == "idle"
    with worker.tx() as tx:
        tx.run("INSERT INTO digest_roles_v1(role_key,sent_at) VALUES ('expired',?)",
               (storage.iso_now(-email.DIGEST_RETENTION - timedelta(minutes=1)),))
    publish(worker)
    assert notification_job.run_once(enabled=True, sender=send)["outcome"] == "evaluated"
    with worker.read_tx() as tx:
        assert [r["role_key"] for r in tx.all("SELECT role_key FROM digest_roles_v1")] == ["fresh"]
    assert not calls


@pytest.mark.parametrize("case", ["stale", "uncoordinated", "legacy", "changed_revision"])
def test_busy_or_untrusted_never_advances_due_work(worker, sink, monkeypatch, case):
    send, calls = sink
    watch(worker, baseline=False)
    guest(worker)
    publish(worker, age=780 if case == "stale" else 10, marker=case != "legacy")
    if case == "uncoordinated":
        with worker.tx() as tx:
            tx.run("DELETE FROM board_refresh_v1")
    with inventory._claim(worker) as lease:
        assert lease is not None
        assert notification_job.run_once(enabled=True, sender=send)["outcome"] == "busy"
    assert not db.active_db_path().exists()
    with monkeypatch.context() as fault:
        if case == "changed_revision":
            fault.setattr(inventory.Owner, "revision", lambda owner: 999)
        assert notification_job.run_once(enabled=True, sender=send)["outcome"] == "withheld"
    with worker.read_tx() as tx:
        assert tx.one("SELECT baseline_done,last_checked_at FROM scouts") == {"baseline_done": 0, "last_checked_at": None}
    assert not count(worker, "alert_deliveries") and not count(worker, "scout_seen") and not calls
    publish(worker)
    result = notification_job.run_once(enabled=True, sender=send)
    assert result["checked"] == 1 and count(worker, "scout_seen") == 1
    assert not count(worker, "inbox_items") and calls == [("guest", {"Fresh"})]


def test_reuses_publication_and_consent_rules_for_both_paths(worker, sink):
    send, calls = sink
    watch(worker)
    watch(worker, "no-mail", mail=False)
    guest(worker)
    publish(worker, peers=True, titles=("Fresh", "Older", "Update"))
    result = notification_job.run_once(enabled=True, sender=send)
    assert result["checked"] == 2 and result["revision"] == 1
    assert calls == [("scout", {"Fresh", "Older", "Update"}), ("guest", {"Fresh"})]
    assert count(worker, "inbox_items") == count(worker, "scout_seen") == 6
    assert count(worker, "email_alert_sent") == 1
    assert notification_job.run_once(enabled=True, sender=send)["guest_attempts"] == 0
    assert len(calls) == 2


def test_ownership_loss_between_paths_requires_reconciliation(worker, sink, monkeypatch):
    send, calls = sink
    watch(worker)
    guest(worker)
    publish(worker)
    revision = inventory.Owner.revision

    def fence(owner):
        if calls:
            raise inventory.OwnershipLost
        return revision(owner)

    monkeypatch.setattr(inventory.Owner, "revision", fence)
    result = notification_job.run_once(enabled=True, sender=send)
    assert result == {"outcome": "reconciliation_required"}
    assert count(worker, "inbox_items") == count(worker, "digest_deliveries") == 1
    assert calls == [("scout", {"Fresh"})] and not count(worker, "alert_deliveries")


def test_opt_out_during_match_and_guest_draft_prevents_side_effects(worker, sink, monkeypatch):
    send, calls = sink
    watch(worker)
    guest(worker)
    publish(worker)
    original, base = scout.match_snapshot, seo._public_base_url

    def pause(*args, **kwargs):
        result = original(*args, **kwargs)
        data.update_profile(worker, "a", 2, {"inbox_enabled": False})
        return result

    def revoke():
        with worker.tx() as tx:
            if tx.one("SELECT 1 FROM alert_deliveries WHERE kind='digest_pending'"):
                tx.run("DELETE FROM email_alerts")
        return base()

    monkeypatch.setattr(scout, "match_snapshot", pause)
    monkeypatch.setattr(seo, "_public_base_url", revoke)
    result = notification_job.run_once(enabled=True, sender=send)
    assert result["checked"] == 1 and not result["failed"]
    assert not any(count(worker, t) for t in ("scout_seen", "inbox_items", "email_alerts", "alert_deliveries"))
    assert not calls


@pytest.mark.parametrize("error", [ConnectionRefusedError, TimeoutError])
def test_guest_retry_uses_durable_receipt_not_revision(worker, sink, error, caplog):
    send, calls = sink
    guest(worker)
    publish(worker)

    def interrupt(*args, **kwargs):
        send(*args, **kwargs)
        raise error("private-fixture-marker")

    first = notification_job.run_once(enabled=True, sender=interrupt)
    rejected = error is ConnectionRefusedError
    assert first["guest_rejected"] == int(rejected) and first["guest_uncertain"] == int(not rejected)
    assert count(worker, "email_alert_sent") == count(worker, "alert_deliveries") == int(not rejected)
    second = notification_job.run_once(enabled=True, sender=send)
    assert first["revision"] == second["revision"] == 1 and second["guest_attempts"] == int(rejected)
    assert notification_job.run_once(enabled=True, sender=send)["guest_attempts"] == 0
    assert len(calls) == 1 + int(rejected) and count(worker, "email_alert_sent") == count(worker, "alert_deliveries") == 1
    assert "private-fixture-marker" not in caplog.text and "@example.invalid" not in caplog.text


def test_catchup_and_failed_scout_digest_keep_the_inbox(worker, sink):
    send, calls = sink
    watch(worker)
    with worker.tx() as tx:
        tx.run("UPDATE scouts SET last_checked_at=?", (storage.iso_now(-timedelta(minutes=30)),))
    publish(worker, age=3, sweep=60)

    def disconnected(*args, **kwargs):
        send(*args, **kwargs)
        raise TimeoutError()

    result = notification_job.run_once(enabled=True, sender=disconnected)
    assert result["scout_errors"] == 1 and result["checked"] == 1
    assert count(worker, "inbox_items") == count(worker, "digest_deliveries") == 1
    assert notification_job.run_once(enabled=True, sender=send)["outcome"] == "idle"
    assert calls == [("scout", {"Fresh"})]


def test_pending_and_error_scouts_on_the_same_revision_without_a_sender(worker):
    watch(worker)
    worker.email = None
    publish(worker)
    assert notification_job.run_once(enabled=True)["checked"] == 1
    for pending, status in ((1, "ok"), (0, "error")):
        with worker.tx() as tx:
            tx.run("UPDATE scouts SET pending_matches=?,last_status=?,last_checked_at=?",
                   (pending, status, storage.iso_now(-timedelta(minutes=31))))
        result = notification_job.run_once(enabled=True)
        assert result["checked"] == 1 and result["revision"] == 1
    assert count(worker, "inbox_items") == 1 and not count(worker, "digest_deliveries")


def test_bounded_pass_rotates_guests_and_leaves_excess_scouts_due(worker, sink, monkeypatch):
    send, calls = sink
    moment = storage.now()
    monkeypatch.setattr(storage, "now", lambda: moment)
    for name in ("a", "b"):
        watch(worker, name)
        guest(worker, name + "-guest")
    publish(worker)
    for n in (1, 2):
        result = notification_job.run_once(enabled=True, sender=send, batch_size=1)
        assert result["guest_attempts"] == result["scout_attempts"] == result["guest_keys_deferred"] == 1
        assert count(worker, "inbox_items") == count(worker, "email_alert_sent") == n
        moment += notification_job.INTERVAL
    assert len(calls) == 4


def test_uneven_guest_pages_cover_the_cohort_without_exposing_identifiers(worker, sink, monkeypatch, caplog):
    send, calls = sink
    caplog.set_level("DEBUG", logger="jobos")
    moment = storage.now()
    monkeypatch.setattr(storage, "now", lambda: moment)
    for number in range(5):
        guest(worker, f"guest{number}")
    publish(worker)
    results = []
    for _ in range(3):
        result = notification_job.run_once(enabled=True, sender=send, batch_size=2)
        assert result["guest_keys_deferred"] == 5 - result["guest_attempts"]
        results.append(result)
        moment += notification_job.INTERVAL
    assert sorted(r["guest_attempts"] for r in results) == [1, 2, 2]
    assert len(calls) == count(worker, "email_alert_sent") == count(worker, "alert_deliveries") == 5
    with worker.read_tx() as tx:
        assert tx.one("SELECT COUNT(DISTINCT alert_id) n FROM email_alert_sent")["n"] == 5
        for row in tx.all("SELECT email,email_hash,recipient_hash FROM email_alerts"):
            assert not any(value in str(results) + caplog.text for value in row.values())


def test_existing_notify_uses_default_sender_and_all_verified_guests(worker, sink, monkeypatch):
    send, calls = sink
    monkeypatch.setattr(email, "send", send)
    watch(worker)
    for n in range(notification_job.MAX_BATCH + 1):
        guest(worker, f"guest{n}")
    publish(worker)
    live_index.initialize_public_index()
    state = live_index.LIVE_INDEX_STATE
    with inventory._claim(worker) as owner:
        assert owner is not None
        inventory.follow(worker, startup=True)
        assert inventory.notifications_ready(owner, state)
        inventory.notify(owner, notification_job.INTERVAL, state)
        inventory.notify(owner, notification_job.INTERVAL, state)
    assert [kind for kind, _ in calls] == ["scout"] + ["guest"] * (notification_job.MAX_BATCH + 1)
    assert count(worker, "email_alert_sent") == notification_job.MAX_BATCH + 1


def test_mailbox_limit_and_downgrade_are_not_overridden_by_injection(worker, sink):
    send, calls = sink
    watch(worker)
    guest(worker)
    worker.billing = billing.Config(requested=True)
    with worker.tx() as tx:
        for tag in ("one", "two"):
            tx.run("INSERT INTO alert_deliveries VALUES (?,?,'digest',?,?)",
                   (tag, data.token_hash(f"guest+{tag}@example.invalid"), storage.iso_now(),
                    email.canonical_email_hash("guest@example.invalid")))
    publish(worker)
    result = notification_job.run_once(enabled=True, sender=send)
    assert result["checked"] == 1 and count(worker, "inbox_items") == 1
    assert not count(worker, "email_alert_sent") and not count(worker, "digest_deliveries") and not calls
