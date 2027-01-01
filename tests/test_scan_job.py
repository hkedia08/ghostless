"""Run the actual scan-job CLI against cold mirrors and one disposable history file."""

import json
import signal
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from storage_fixtures import live_env as live_env

from jobos import checker, db, history, inventory, scan_job, seo, workday_cxs
from jobos import live_index as live
from jobos.crawl import CrawlPolicy
from jobos.saas import alerts, email, inbox
from jobos.saas.storage import Database

GH = dict(name="Fixture", slug="fixture", ats_type="greenhouse",
          url="https://boards-api.greenhouse.io/v1/boards/fixture/jobs")
LINK = dict(name="Link", slug="link", ats_type="greenhouse", link_only=True, career_url="https://link.example.test/jobs")
POSTING = {"id": 1, "title": "Software Engineer", "absolute_url": "https://fixture.example.test/1"}


@pytest.fixture
def job(live_env, tmp_path, monkeypatch, capsys):
    for key in ("EMAIL_PROVIDER", "EMAIL_FROM", "BILLING_ENABLED", "GHOSTLESS_WEBHOOK_URL", "JOBOS_WEBHOOK_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GHOSTLESS_SCAN_JOB", "1")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(live, "PUBLIC_INDEX_PATH", tmp_path / "catalog.json")
    state = SimpleNamespace(now=datetime.now(UTC).replace(microsecond=0) - timedelta(hours=30),
                            calls=[], boards=[GH, LINK], hosts=[], payload={"jobs": [POSTING]}, challenge=True)
    monkeypatch.setattr(scan_job, "datetime", SimpleNamespace(now=lambda zone: state.now))
    monkeypatch.setattr(live, "utc_now", lambda: history._stamp(state.now))
    monkeypatch.setattr(live, "CrawlPolicy", lambda: CrawlPolicy(utc=lambda: state.now, sleep=AsyncMock()))

    def denied(*args, **kwargs):
        pytest.fail("Unexpected network, background work or delivery")

    def feed(request):
        if request.method == "GET" and str(request.url) == GH["url"]:
            state.calls.append("fixture")
            return httpx.Response(200, json=state.payload, request=request)
        if request.method == "GET" and request.url.host == "api.smartrecruiters.com":
            state.calls.append("window")
            return httpx.Response(200, json={"content": []}, request=request)
        if request.method == "POST" and request.url.host in state.hosts:
            slug = request.url.host.split(".")[0]
            state.calls.append(slug)
            if slug == "challenge" and state.challenge:
                return httpx.Response(403, headers={"cf-mitigated": "challenge"}, request=request)
            return httpx.Response(200, json={"total": 0, "jobPostings": []}, request=request)
        denied()

    transport = httpx.MockTransport(feed)

    async def post(ep, address, body):
        return await transport.handle_async_request(httpx.Request("POST", ep.url, json=body))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport.handle_async_request)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", denied)
    monkeypatch.setattr(workday_cxs, "public_address", AsyncMock(return_value="192.0.2.1"))
    monkeypatch.setattr(workday_cxs, "_post", post)
    for module, name in ((inventory, "notify"), (email, "send"), (inbox, "run_due_checks"),
                         (alerts, "dispatch"), (live, "live_index_background_loop")):
        monkeypatch.setattr(module, name, denied)

    def run(revision, exit_code, outcome, *, extra=()):
        state.calls.clear()
        live.PUBLIC_INDEX_PATH.write_text(json.dumps(dict(boards=state.boards, allowed_hosts=state.hosts)), encoding="utf-8")
        previous = signal.getsignal(signal.SIGTERM)
        with monkeypatch.context() as cold:
            initial = dict(live.LIVE_INDEX_STATE, running=False, last_error=None, by_ats={}, inventory={"revision": 0})
            cold.setattr(live, "LIVE_INDEX_STATE", initial)
            cold.setattr(seo, "LIVE_INDEX_STATE", initial)
            cold.setattr(seo, "_SNAPSHOT", None)
            cold.setattr(seo, "_RENDERERS", None)
            args = ["--expected-revision", str(revision)] if revision is not None else []
            code = scan_job.main([*args, *extra])
        stdout = capsys.readouterr().out
        assert len(stdout.splitlines()) == 1 and "example.test" not in stdout and str(tmp_path) not in stdout
        result = json.loads(stdout)
        assert result["outcome"] == outcome and result["exit"] == code == exit_code, result
        assert signal.getsignal(signal.SIGTERM) == previous and history.get_history_db() is None
        assert db.active_db_path() == tmp_path / "index.db" and not db.active_db_path().exists()
        assert not list(tmp_path.glob("ghostless-scan-*"))
        return result

    state.run = run
    # The checker catalog is process-cached; never let this fixture's two-board catalog outlive it.
    checker._catalog.cache_clear()
    try:
        with closing(Database(history.history_url(), history_only=True)) as store:
            state.store = store
            yield state
    finally:
        checker._catalog.cache_clear()


def test_explicit_opt_in_storage_and_delivery_guards(job, monkeypatch):
    for key, value, outcome in (
        ("GHOSTLESS_SCAN_JOB", "0", "disabled"), ("EMAIL_PROVIDER", "smtp", "unsafe_runtime"),
        ("SAAS_EXPECTED_OIDC_ISSUER", "", "unsafe_runtime"),
        ("GHOSTLESS_HISTORY_DATABASE_URL", "", "invalid_storage"),
        ("GHOSTLESS_HISTORY_DATABASE_URL", "sqlite:///scratch.db", "invalid_storage"),
    ):
        with monkeypatch.context() as env:
            env.setenv(key, value)
            env.setenv("DATABASE_URL", job.store._url)
            job.run(0, 2, outcome)
    job.run(None, 2, "invalid_arguments")
    job.run(-1, 2, "invalid_arguments")
    job.run(0, 2, "invalid_arguments", extra=("--url", "https://other.example.test"))
    assert not job.store._path.exists() and not job.calls
    job.boards.append({**GH, "url": "https://other.example.test"})
    job.run(0, 2, "invalid_catalog")
    assert not job.calls


def test_one_owner_six_hour_gate_failure_recovery_and_authoritative_zero(job):
    with inventory._claim(job.store) as incumbent:
        assert incumbent and job.run(0, 3, "busy")["start_revision"] is None and not job.calls
    first = job.run(0, 0, "published")
    assert first["end_revision"] == first["visible_jobs"] == 1 and job.calls == ["fixture"]
    assert first["scan"]["link_only"] == 1 and first["next_sweep_at"] == history._stamp(job.now + timedelta(hours=6))
    job.now += timedelta(hours=6) - timedelta(seconds=1)
    assert not job.run(1, 5, "not_due")["published"] and not job.calls
    job.now += timedelta(seconds=1)
    assert job.run(0, 10, "reconciliation_required")["start_revision"] == 1 and not job.calls
    job.payload = {"jobs": [], "meta": {"total": 1}}
    failed = job.run(1, 4, "committed_degraded")
    assert failed["published"] and failed["visible_jobs"] == failed["scan"]["failed"] == 1
    assert failed["jobs_indexed"] == 0 and job.calls == ["fixture", "fixture"]
    with job.store.read_tx() as tx:
        assert tx.one("SELECT disappeared_at FROM job_observations")["disappeared_at"] is None
    job.now += timedelta(hours=6)
    job.payload = {"jobs": [POSTING]}
    recovered = job.run(2, 0, "published")
    assert recovered["visible_jobs"] == 1 and recovered["new_jobs"] == 0
    job.now += timedelta(hours=6)
    job.payload = {"jobs": [], "meta": {"total": 0}}
    empty = job.run(3, 0, "confirmed_empty")
    assert empty["published"] and empty["visible_jobs"] == 0 and empty["scan"]["complete"] == 1
    with job.store.read_tx() as tx:
        assert tx.one("SELECT disappeared_at FROM job_observations")["disappeared_at"]
    job.now += timedelta(hours=6)
    job.payload = {"jobs": [], "error": "fixture"}
    assert job.run(4, 4, "committed_degraded")["visible_jobs"] == 0


def test_incomplete_zero_is_not_confirmed_even_with_healthy_peer(job):
    job.boards.append(dict(name="Window", slug="window", ats_type="smartrecruiters",
                           url="https://api.smartrecruiters.com/v1/companies/window/postings"))
    job.payload = {"jobs": [], "meta": {"total": 0}}
    result = job.run(0, 4, "committed_degraded")
    assert result["scan"]["partial"] == result["scan"]["complete"] == 1
    assert result["visible_jobs"] == 0 and result["published"]


@pytest.mark.parametrize("near_sweep", [False, True])
def test_recovery_respects_cluster_pause_limit_and_original_sweep(job, near_sweep):
    peers = [f"peer{i:02d}" for i in range(inventory.RECOVERY_LIMIT + 1)]
    for slug in ("challenge", *peers):
        host = f"{slug}.wd1.myworkdayjobs.com"
        job.hosts.append(host)
        job.boards.append(dict(name=slug.title(), slug=slug, ats_type="workday",
                               url=f"https://{host}/wday/cxs/{slug}/Site/jobs"))
    start = job.now
    first = job.run(0, 4, "committed_degraded")
    assert sorted(job.calls) == ["challenge", "fixture"] and first["scan"]["skipped"] == len(peers)
    assert first["next_recovery_at"] == history._stamp(start + timedelta(minutes=15))
    job.now = start + timedelta(minutes=14, seconds=59)
    assert job.run(1, 5, "not_due")["end_revision"] == 1 and not job.calls
    if near_sweep:
        job.now = start + timedelta(hours=5, minutes=45)
        assert job.run(1, 5, "not_due")["next_recovery_at"] is None and not job.calls
        revision = 1
    else:
        job.now += timedelta(seconds=1)
        catch = job.run(1, 4, "committed_degraded")
        assert catch["scope"] == "catch_up" and job.calls == peers[:-1]
        assert catch["scan"]["complete"] == inventory.RECOVERY_LIMIT and catch["coverage"]["workday"]["skipped"] == 1
        assert catch["next_sweep_at"] == first["next_sweep_at"] and catch["next_recovery_at"] is None
        revision = 2
        assert not job.run(revision, 5, "not_due")["published"] and not job.calls
    job.now = start + timedelta(hours=6)
    job.challenge = False
    assert job.run(revision, 0, "published")["scope"] == "sweep"
    assert sorted(job.calls) == ["challenge", "fixture", *peers]


def test_reserved_recovery_is_not_rearmed_by_interruption(job, monkeypatch):
    job.store.migrate()
    with inventory._claim(job.store) as owner:
        owner.pause("greenhouse", "", history._stamp(job.now + timedelta(minutes=1)))
    assert job.run(0, 4, "committed_degraded")["scan"]["skipped"] == 1 and not job.calls
    job.now += timedelta(minutes=1)
    reserve = inventory.Owner.take_recovery

    def interrupt(*args):
        rows = reserve(*args)
        assert len(rows) == 1
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        return rows

    with monkeypatch.context() as fault:
        fault.setattr(inventory.Owner, "take_recovery", interrupt)
        assert job.run(1, 130, "cancelled")["end_revision"] == 1 and not job.calls
    assert job.run(1, 5, "not_due")["next_recovery_at"] is None and not job.calls


@pytest.mark.parametrize("during", [False, True])
def test_interruption_before_and_inside_shielded_commit(job, monkeypatch, during):
    module, boundary = (inventory, "publish") if during else (live, "_stage_batch")
    original = getattr(module, boundary)

    def interrupt(*args, **kwargs):
        value = original(*args, **kwargs)
        # Invoke the installed handler, not an OS signal against the test process.
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        return value

    with monkeypatch.context() as fault:
        fault.setattr(module, boundary, interrupt)
        stopped = job.run(0, 130, "cancelled")
    assert stopped["published"] is None and stopped["end_revision"] == int(during)
    if during:
        assert job.run(0, 10, "reconciliation_required")["end_revision"] == 1 and not job.calls
    else:
        assert job.run(0, 0, "published")["end_revision"] == 1 and job.calls == ["fixture"]


def test_durable_commit_then_mirror_failure_is_not_a_rollback(job, monkeypatch):
    def reject(*args, **kwargs):
        raise sqlite3.OperationalError("synthetic mirror failure")

    monkeypatch.setattr(seo, "publish_snapshot", reject)
    result = job.run(0, 10, "reconciliation_required")
    assert result["published"] is None and result["end_revision"] == 1
    assert not job.run(0, 10, "reconciliation_required")["published"] and not job.calls


def test_deadline_releases_lease_without_fetching(job, monkeypatch):
    with monkeypatch.context() as fault:
        fault.setattr(scan_job, "MAX_SECONDS", 0)
        assert not job.run(0, 124, "timeout")["published"] and not job.calls
    assert job.run(0, 0, "published")["end_revision"] == 1
