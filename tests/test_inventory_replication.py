"""Synthetic public inventories only. The shared store comes from storage_fixtures."""

import asyncio
import threading
import weakref
from contextlib import closing
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from xml.etree import ElementTree as ET

import httpx
import pytest
from fastapi.testclient import TestClient

from jobos import history, live_index as live, seo, server, workday_cxs as wd
from jobos.crawl import CrawlPolicy
from jobos.db import get_conn
from jobos.server import app
from storage_fixtures import empty_db as empty_db, live_env as live_env


def board(slug):
    return dict(name=slug.title(), slug=slug, ats_type="greenhouse", career_url=f"https://{slug}.test/careers",
                url=f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")


def postings(count):
    published = history._stamp(datetime.now(UTC) - timedelta(hours=1))
    return {"jobs": [dict(id=i, title=f"Engineer {i}", first_published=published, location={"name": "Pune"},
                          absolute_url=f"https://jobs.example.test/fixtures/jobs/{i}") for i in range(1, count + 1)]}


async def crawl(handler, **kwargs):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        return await live.refresh_live_index(client=client, concurrency=1, **kwargs)


def refresh(n):
    result = asyncio.run(crawl(lambda _: httpx.Response(200, json=postings(n))))
    assert result["boards_ok"] == 1 and result["jobs_indexed"] == n


@pytest.fixture
def shared(empty_db, live_env, monkeypatch):
    monkeypatch.setenv("GHOSTLESS_HISTORY_DATABASE_URL", empty_db._url)
    monkeypatch.setattr(live, "load_public_catalog", lambda *_: [board("fixture")])
    for key, value in {"running": False, "last_error": None, "boards_err": 0}.items():
        monkeypatch.setitem(live.LIVE_INDEX_STATE, key, value)
    return empty_db


def check_inventory(client, n):
    jobs = client.get("/api/jobs").json()
    assert jobs["total"] == len(jobs["items"]) == n
    assert client.get("/api/jobs?q=Engineer").json()["total"] == n
    assert client.get("/api/companies").json()["items"][0]["jobs_found"] == n
    assert client.get("/api/companies/fixture").json()["total_open"] == n
    assert client.get("/api/report").json()["total_roles"] == n
    assert client.get("/healthz").json()["active_jobs"] == n
    assert len(ET.fromstring(client.get("/api/feed.xml").content).findall("./channel/item")) == n
    page = client.get("/companies/fixture")
    assert page.status_code == 200 and ("Engineer 2" in page.text) == (n >= 2)


def test_nonempty_reader_restarts_on_the_latest_publication(shared, monkeypatch, tmp_path):
    for path, expected in (("a", 0), ("b", 1), ("a", 1), ("b", 2)):
        monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / f"{path}.db"))
        with TestClient(app) as client:
            check_inventory(client, expected)
            if path == "a":
                refresh(expected + 1)
                check_inventory(client, expected + 1)
    with shared.read_tx() as tx:
        assert tx.one("SELECT MAX(version) AS v FROM schema_migrations")["v"] == 7
        assert tx.one("SELECT COUNT(*) AS n FROM job_observations WHERE disappeared_at IS NULL")["n"] == 2


def test_reader_releases_restore_rows_before_rebuild_and_startup_index_after_publish(shared, monkeypatch, tmp_path):
    from jobos import inventory

    with TestClient(app):
        refresh(4)
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "reader.db"))
    with TestClient(app) as client:
        startup = weakref.ref(seo.get_seo_snapshot().ext_index)
        assert client.get("/api/jobs").json()["total"] == 4
        observations = []
        read = history.Tx.all
        build = seo.build_seo_snapshot

        class Observation(dict):
            pass

        def watch_rows(tx, sql, params=()):
            rows = read(tx, sql, params)
            if rows and "first_published_seen" in rows[0]:
                rows = [Observation(row) for row in rows]
                observations.extend(weakref.ref(row) for row in rows)
            return rows

        def rebuild(conn):
            assert startup() is seo.get_seo_snapshot().ext_index
            # The loop variable may still reference its last row, but not the whole restore batch.
            assert len(observations) == 4 and sum(ref() is not None for ref in observations) <= 1
            return build(conn)

        monkeypatch.setattr(history.Tx, "all", watch_rows)
        monkeypatch.setattr(seo, "build_seo_snapshot", rebuild)
        with shared.tx() as tx:
            assert tx.run("UPDATE job_observations SET salary_text='Revised'") == 4
            assert inventory.publish(tx)["revision"] == 2
        assert inventory.follow(shared) is not None
        assert startup() is None and not any(ref() is not None for ref in observations)
        assert [job["salary_text"] for job in client.get("/api/jobs").json()["items"]] == ["Revised"] * 4


def smart_scan(monkeypatch, *, empty=False):
    source = dict(name="Sample", slug="sample", ats_type="smartrecruiters",
                  url="https://api.smartrecruiters.com/v1/companies/sample/postings")
    monkeypatch.setattr(live, "load_public_catalog", lambda *_: [source, board("healthy")])
    item = {"id": "42", "name": "Software Engineer", "releasedDate": history._stamp(datetime.now(UTC) - timedelta(hours=1))}

    def respond(request):
        if request.url.host == "api.smartrecruiters.com":
            return httpx.Response(200, json={"totalFound": 0, "content": []} if empty else {"totalFound": 2, "content": [item]})
        return httpx.Response(200, json=postings(1))

    return asyncio.run(crawl(respond))


def test_smartrecruiters_first_partial_matches_cold_follower(shared, monkeypatch, tmp_path):
    from jobos.saas import alerts

    def sample(client):
        [job] = client.get("/api/jobs?company=Sample").json()["items"]
        assert job["source_truncated"] and not job["source_retained"] and not job["source_health_ok"]
        assert not any(j["company_name"] == "Sample" for j in alerts._fresh_jobs())
        return job["job_hash"], job["first_seen_at"], job["last_seen_at"]

    with TestClient(app) as client:
        assert smart_scan(monkeypatch)["published"]
        original = sample(client)
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "follower.db"))
    with TestClient(app) as client:
        assert client.get("/healthz").json()["indexing"]["inventory"]["revision"] == 1
        assert sample(client) == original


def test_complete_empty_replaces_warm_smartrecruiters_sample(shared, monkeypatch, tmp_path):
    from jobos.saas import alerts

    with TestClient(app) as client:
        assert smart_scan(monkeypatch)["published"]
        assert client.get("/api/jobs?company=Sample").json()["total"] == 1
        # A legacy mirror can also hold an ID absent from durable history altogether.
        with closing(get_conn()) as conn, conn:
            conn.execute("""INSERT INTO jobs(job_hash,external_job_id,company_name,tier,ats_type,title,url,
                            first_seen_at,last_seen_at,first_published_at,days_open,freshness_tier)
                            SELECT 'legacy','55',company_name,tier,ats_type,title,url,first_seen_at,last_seen_at,
                                   first_published_at,days_open,freshness_tier FROM jobs WHERE company_name='Sample'""")
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "writer.db"))
    with TestClient(app):
        assert smart_scan(monkeypatch, empty=True)["published"]
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "index.db"))
    with TestClient(app) as client:
        assert not client.get("/api/jobs?company=Sample").json()["total"]
        assert not client.get("/api/companies/sample").json()["total_open"]
        assert not any(j["company_name"] == "Sample" for j in alerts._fresh_jobs())


def test_warm_reader_missing_empty_revision_sees_only_current_native_id(shared, monkeypatch, tmp_path):
    def publish(title):
        data = postings(1)
        data["jobs"][0].update(id=7, title=title, absolute_url="https://jobs.example.test/fixture/jobs/7")
        return asyncio.run(crawl(lambda _: httpx.Response(200, json=data)))

    with TestClient(app):
        publish("Engineer")
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "other.db"))
    with TestClient(app):
        assert asyncio.run(crawl(lambda _: httpx.Response(200, json=postings(0))))["published"]
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "cold.db"))
    with TestClient(app):
        publish("Senior Engineer")
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "index.db"))
    with TestClient(app) as client:
        assert [j["title"] for j in client.get("/api/jobs").json()["items"]] == ["Senior Engineer"]
        assert client.get("/api/companies/fixture").json()["total_open"] == 1
        assert len(ET.fromstring(client.get("/api/feed.xml").content).findall("./channel/item")) == 1


def test_rejected_publication_keeps_the_last_good_inventory(shared, monkeypatch):
    from jobos import inventory

    with TestClient(app) as client:
        refresh(1)
        check_inventory(client, 1)
        with monkeypatch.context() as scope:
            def reject(*args, **kwargs):
                raise TimeoutError("synthetic failure")

            scope.setattr(history, "sync_board_batch_to_history", reject)
            asyncio.run(crawl(lambda _: httpx.Response(200, json=postings(2))))
        check_inventory(client, 1)
        with closing(get_conn()) as conn:
            assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
        assert seo.get_seo_snapshot().total_jobs == 1
        with shared.read_tx() as tx:
            assert tx.one("SELECT COUNT(*) AS n FROM job_observations")["n"] == 1
        failed = client.get("/healthz").json()
        assert not failed["ok"] and failed["ready"] and "refresh_failed" in failed["launch_blockers"]
        assert failed["indexing"]["inventory"]["revision"] == 1
        inventory.follow(shared)
        assert "refresh_failed" in client.get("/healthz").json()["launch_blockers"]
        refresh(2)
        assert client.get("/healthz").json()["indexing"]["inventory"]["revision"] == 2


def test_old_or_complete_when_later_batch_fails(shared, monkeypatch):
    from jobos import inventory

    with TestClient(app) as client:
        refresh(1)
        boards = [board("fixture"), *(board(f"board{i}") for i in range(12))]
        monkeypatch.setattr(live, "load_public_catalog", lambda *_: list(boards))
        sync = history.sync_board_batch_to_history
        writes = []

        def interrupted(*args):
            writes.append(sync(*args))
            with shared.read_tx() as tx:
                assert inventory.current(tx)["revision"] == 1
                assert tx.one("SELECT COUNT(*) AS n FROM job_observations")["n"] == 1
            check_inventory(client, 1)
            if len(writes) == 2:
                raise TimeoutError("rollback second batch")

        with monkeypatch.context() as scoped:
            scoped.setattr(history, "sync_board_batch_to_history", interrupted)
            result = asyncio.run(crawl(lambda _: httpx.Response(200, json=postings(2))))
            assert not result["published"] and len(writes) == 2
        check_inventory(client, 1)
        with shared.read_tx() as tx:
            assert inventory.current(tx)["revision"] == 1
            assert tx.one("SELECT COUNT(*) AS n FROM board_crawl_state")["n"] == 1
        assert asyncio.run(crawl(lambda _: httpx.Response(200, json=postings(2))))["published"]
        with shared.read_tx() as tx:
            assert inventory.current(tx)["revision"] == 2
            assert tx.one("SELECT COUNT(*) AS n FROM job_observations")["n"] == 26
        assert client.get("/api/jobs").json()["total"] == 26


def test_loss_during_delayed_fetch_fences_old_owner_and_notifications(shared, monkeypatch):
    from jobos import inventory
    from jobos.saas import inbox

    async def race():
        db = history.get_history_db()
        started, resume = asyncio.Event(), asyncio.Event()

        async def slow(_):
            started.set()
            await resume.wait()
            return httpx.Response(200, json=postings(3))

        async with inventory.claim(db) as first:
            assert first
            for _ in range(3):
                first.check()
            async with inventory.claim(shared) as contender:
                assert contender is None
            request = asyncio.create_task(crawl(slow, owner=first))
            await asyncio.wait_for(started.wait(), timeout=5)
            # Drop only our own disposable session (or file handle), not the database.
            (first.connection if db.postgres else first.lock_file).close()
            async with inventory.claim(db) as second:
                assert second
                assert (await crawl(lambda _: httpx.Response(200, json=postings(2)), owner=second))["published"]
                resume.set()
                with pytest.raises(inventory.OwnershipLost):
                    await request
                assert second.revision() == 2
                state = {"inventory": {"revision": 2, "synchronized": True}, "running": False}
                monkeypatch.setattr(inbox, "run_due_checks", lambda *a, **k: pytest.fail("lost owner notified"))
                with pytest.raises(inventory.OwnershipLost):
                    inventory.notify(first, timedelta(), state)
        async with inventory.claim(shared) as third:
            assert third and third.revision() == 2

    with TestClient(app) as client:
        refresh(1)
        asyncio.run(race())
        check_inventory(client, 2)
        health = client.get("/healthz").json()
        assert health["ok"] and health["indexing"]["inventory"]["synchronized"]
        with shared.read_tx() as tx:
            assert tx.one("SELECT COUNT(*) AS n FROM job_observations WHERE disappeared_at IS NULL")["n"] == 2


def test_same_revision_recovers_only_after_validating_the_snapshot(shared, monkeypatch):
    from jobos import inventory

    def unavailable(*args, **kwargs):
        raise TimeoutError("synthetic interruption")

    with TestClient(app) as client:
        refresh(1)
        assert client.get("/api/jobs?only_new=true").json()["total"] == 1
        for target, method in ((inventory, "current"), (seo, "build_seo_snapshot")):
            with monkeypatch.context() as fault:
                fault.setattr(target, method, unavailable)
                with pytest.raises(TimeoutError):
                    inventory.follow(shared)
            health = client.get("/healthz").json()
            assert health["ready"] and not health["indexing"]["inventory"]["synchronized"]
        inventory.follow(shared)
        health = client.get("/healthz").json()
        assert health["ok"] and health["indexing"]["inventory"]["revision"] == 1
        assert client.get("/api/jobs?only_new=true").json()["total"] == 1
        monkeypatch.setattr(seo, "build_seo_snapshot", unavailable)
        assert inventory.follow(shared) is None


def test_idle_owner_recovers_after_a_failed_revision_poll_without_crawling(shared, monkeypatch):
    from jobos import inventory

    async def exercise():
        loop = asyncio.get_running_loop()
        checked = asyncio.Event()
        revision = inventory.Owner.revision
        polls = 0

        def interrupted(owner):
            nonlocal polls
            polls += 1
            if polls == 1:
                raise TimeoutError("synthetic coordination interruption")
            if polls == 3:
                loop.call_soon_threadsafe(checked.set)
            return revision(owner)

        monkeypatch.setattr(inventory.Owner, "revision", interrupted)
        monkeypatch.setattr(inventory, "POLL_SECONDS", .05)
        refresh_mock = AsyncMock()
        monkeypatch.setattr(live, "refresh_live_index", refresh_mock)
        task = asyncio.create_task(live.live_index_background_loop(snapshot_age=0))
        try:
            await asyncio.wait_for(checked.wait(), 5)
        finally:
            task.cancel()
            await task
        refresh_mock.assert_not_called()

    with TestClient(app) as client:
        refresh(1)
        asyncio.run(exercise())
        health = client.get("/healthz").json()
        assert health["ok"] and health["indexing"]["inventory"]["revision"] == 1


def test_cancel_and_error_release_the_same_session(shared):
    from jobos import inventory

    async def exercise():
        db = history.get_history_db()
        entered = asyncio.Event()

        async def blocked():
            async with inventory.claim(db) as lease:
                for _ in range(3):
                    lease.check()
                    assert lease.revision() == 0
                entered.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(blocked())
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ValueError, match="fixture"):
            async with inventory.claim(shared) as replacement:
                assert replacement and replacement.revision() == 0
                raise ValueError("fixture")
        async with inventory.claim(db) as recovered:
            assert recovered and recovered.revision() == 0

    with TestClient(app):
        asyncio.run(exercise())


def test_scheduler_releases_before_shutdown_even_when_last_flush_fails(shared, monkeypatch):
    from jobos import inventory

    acquired = threading.Event()
    owner_reads = inventory.Owner.revision
    held = []

    def read(owner):
        revision = owner_reads(owner)
        held.append(owner)
        acquired.set()
        return revision

    async def fail_flush():
        assert held and not held[-1].active
        with inventory._claim(shared) as replacement:
            assert replacement
        raise TimeoutError("final flush fixture")

    monkeypatch.setattr(inventory.Owner, "revision", read)
    monkeypatch.setattr(server, "_flush_counters", fail_flush)
    monkeypatch.setattr(live, "initial_crawl_delay", lambda *a, **k: 3600)
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "0")
    with pytest.raises(TimeoutError, match="final flush fixture"), TestClient(app):
        assert acquired.wait(5)
        db = history.get_history_db()
        with inventory._claim(shared) as blocked:
            assert blocked is None
    assert history.get_history_db() is None
    assert not db.pool or db.pool.closed


def test_legacy_marker_zero_and_stale_success_are_not_healthy(shared, monkeypatch, tmp_path):
    from jobos import inventory

    shared.migrate()
    live.initialize_public_index()
    item = dict(title="Engineer 1", location="Pune", external_job_id="1", url="https://jobs.example.test/fixtures/jobs/1")
    batch = [(board("fixture"), [item], True)]
    stamp = history._stamp(datetime.now(UTC) - timedelta(hours=13))
    with monkeypatch.context() as scoped:
        scoped.setattr(live, "utc_now", lambda: stamp)
        live._persist_batch_results(batch)
        history.sync_board_batch_to_history(shared, batch)
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "bridge.db"))
    with TestClient(app) as client:
        check_inventory(client, 1)
        health = client.get("/healthz").json()
        assert health["indexing"]["inventory"]["revision"] == 0 and not health["ok"] and health["ready"]
        assert {"inventory_stale", "inventory_unsynchronized"} <= set(health["launch_blockers"])
        assert inventory.follow(shared) is None
        refresh(1)
        assert client.get("/healthz").json()["status"] == "healthy"


def capture_scheduler(monkeypatch):
    scheduler = AsyncMock()
    monkeypatch.setattr(server, "live_index_background_loop", scheduler)
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "0")
    return scheduler


def test_legacy_failed_check_is_not_a_new_catalog_board(shared, monkeypatch, tmp_path):
    healthy, missing = board("healthy"), board("missing")
    monkeypatch.setattr(live, "load_public_catalog", lambda *_: [healthy, missing])
    shared.migrate()
    live.initialize_public_index()
    stamp = history._stamp(datetime.now(UTC) - timedelta(hours=1))
    role = dict(title="Engineer", external_job_id="1", url="https://jobs.example.test/1")
    batch = [(healthy, [role], True), (missing, [], False)]
    live._persist_batch_results(batch, checked_at=stamp)
    history.sync_board_batch_to_history(shared, batch)

    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "bridge.db"))
    scheduler = capture_scheduler(monkeypatch)
    with TestClient(app) as client:
        health = client.get("/healthz").json()
        assert health["ready"] and not health["indexing"]["inventory"]["synchronized"]
        assert not scheduler.call_args.kwargs["missing_boards"]
        with closing(get_conn()) as conn:
            assert tuple(conn.execute("SELECT last_checked_at,health_ok,fail_streak FROM companies"
                                      " WHERE name='Missing'").fetchone()) == (stamp, 0, 1)


@pytest.mark.parametrize("expired", [False, True])
def test_cluster_skip_survives_cold_publication_and_gets_next_turn(shared, monkeypatch, tmp_path, expired):
    cluster = [dict(name=slug.title(), slug=slug, ats_type="workday",
                    url=f"https://{slug}.wd1.myworkdayjobs.com/wday/cxs/{slug}/Site/jobs")
               for slug in ("first", "second")]
    monkeypatch.setattr(live, "load_public_catalog", lambda *_: [*cluster, board("healthy")])
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)
    previous = history._stamp(now - timedelta(hours=80)) if expired else None
    if expired:
        shared.migrate()
        live.initialize_public_index()
        batch = [(b, [dict(title="Engineer", external_job_id="R1",
                           url=wd.parse_workday_cxs_url(b["url"]).career_url + "/job/Engineer_R1")], True)
                 for b in cluster]
        live._persist_batch_results(batch, checked_at=previous)
        history.sync_board_batch_to_history(shared, batch)
    calls = []

    async def page(ep, address, body):
        calls.append(ep.tenant)
        request = httpx.Request("POST", ep.url)
        if len(calls) == 1:
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, request=request)
        return httpx.Response(200, request=request, json={"total": 1, "jobPostings": [
            {"title": "Engineer", "externalPath": "/job/Engineer_R1"}]})

    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    monkeypatch.setattr(wd, "_post", page)

    def scan(*, catch_up=False):
        healthy = postings(1)
        healthy["jobs"][0]["first_published"] = history._stamp(now - timedelta(hours=8))
        policy = CrawlPolicy(sleep=AsyncMock(), utc=lambda: datetime.fromisoformat(live.utc_now()))
        return asyncio.run(crawl(lambda _: httpx.Response(200, json=healthy), policy=policy, catch_up=catch_up))

    def check_skip(client):
        assert client.get("/api/jobs").json()["total"] == 1
        health = client.get("/healthz").json()
        version = health["indexing"]["inventory"]
        assert version["failed_boards"] == version["skipped_boards"] == 1
        assert version["coverage"]["workday"]["total"] == 2
        assert set(health["warnings"]) == {"board_errors", "boards_skipped"}
        [peer] = client.get("/api/companies?q=Second&has_jobs=false").json()["items"]
        assert (peer["last_checked_at"], peer["health_ok"], peer["fail_streak"]) == (previous, 0, 0)
        assert peer["check_status"] == "skipped" and "Check skipped" in client.get("/companies/second").text

    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "owner.db"))
    monkeypatch.setattr(live, "utc_now", lambda: history._stamp(now - timedelta(hours=6)))
    with TestClient(app) as client:
        result = scan()
        assert result["published"] and calls == ["first"]
        metrics = result["by_ats"]["workday"]
        assert (metrics["boards_err"], metrics["skipped"], metrics["retries"]) == (1, 1, 0)
        assert metrics["http_statuses"] == {"403": 1}
        check_skip(client)
        with shared.read_tx() as tx:
            assert tx.one("SELECT last_ok_at FROM board_crawl_state WHERE company_name='Second'")["last_ok_at"] == previous
            assert not tx.one("SELECT 1 FROM job_observations WHERE disappeared_at IS NOT NULL")

    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "next.db"))
    scheduler = capture_scheduler(monkeypatch)
    with TestClient(app) as client:
        check_skip(client)
        assert not scheduler.call_args.kwargs["missing_boards"]
        assert not scan(catch_up=True)["published"] and calls == ["first"]
        monkeypatch.setattr(live, "utc_now", lambda: history._stamp(now))
        result = scan()
        assert calls == ["first", "second", "first"] and result["boards_ok"] == 3
        assert result["new_jobs"] == (0 if expired else 2)
        assert client.get("/api/jobs").json()["total"] == 3
        monkeypatch.setattr(live, "utc_now", lambda: history._stamp(now - timedelta(hours=1)))
        with pytest.raises(ValueError, match="Cannot publish an older board check"):
            scan()
        assert client.get("/healthz").json()["indexing"]["inventory"]["revision"] == 2
        with shared.read_tx() as tx:
            assert tx.one("SELECT last_checked_at FROM board_crawl_state WHERE company_name='Second'")["last_checked_at"] == history._stamp(now)
            assert not tx.one("SELECT 1 FROM job_observations WHERE disappeared_at IS NOT NULL OR reappearance_count>0")


@pytest.mark.parametrize("second_challenge", [False, True])
def test_owner_handoff_respects_pause_and_reserves_one_bounded_catch_up(shared, monkeypatch, tmp_path, second_challenge):
    from jobos import inventory
    from jobos.saas import alerts

    cluster = [dict(name=slug.title(), slug=slug, ats_type="workday",
                    url=f"https://{slug}.wd1.myworkdayjobs.com/wday/cxs/{slug}/Site/jobs")
               for slug in ("challenge", *(f"peer{i:02}" for i in range(inventory.RECOVERY_LIMIT + 1)))]
    monkeypatch.setattr(live, "load_public_catalog", lambda *_: [*cluster, board("healthy")])
    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)
    monkeypatch.setattr(live, "utc_now", lambda: history._stamp(now))
    calls = []

    async def page(ep, address, body):
        calls.append(ep.tenant)
        request = httpx.Request("POST", ep.url)
        if len(calls) == 1 or (second_challenge and len(calls) == 2):
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, request=request)
        return httpx.Response(200, request=request, json={"total": 1, "jobPostings": [
            {"title": "Engineer", "externalPath": "/job/Engineer_R1"}]})

    monkeypatch.setattr(wd, "_post", page)

    def scan(*, catch_up=False):
        def healthy(_):
            assert not catch_up
            return httpx.Response(200, json=postings(1))

        return asyncio.run(crawl(healthy, policy=CrawlPolicy(utc=lambda: now, sleep=AsyncMock()), catch_up=catch_up))

    with TestClient(app) as client:
        first = history._stamp(now - timedelta(hours=1))
        peers = [({**b, "truncated": True}, [dict(title="Engineer", external_job_id="R1",
                  url=wd.parse_workday_cxs_url(b["url"]).career_url + "/job/Engineer_R1",
                  first_published_at=first)], True) for b in cluster[1:]]
        live._persist_batch_results(peers, checked_at=first)
        history.sync_board_batch_to_history(history.get_history_db(), peers)
        assert scan()["boards_skipped"] == len(peers) and calls == ["challenge"]
        version = client.get("/healthz").json()["indexing"]["inventory"]
        assert version["next_recovery_at"] == history._stamp(now + timedelta(minutes=15))
        assert version["last_sweep_at"] == history._stamp(now)
        assert not any(j["company_name"].startswith("Peer") for j in alerts._fresh_jobs())
        assert not scan(catch_up=True)["published"]
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "next-owner.db"))
    with TestClient(app) as client:
        assert client.get("/healthz").json()["indexing"]["inventory"] == version
        jobs = client.get("/api/jobs?q=Peer").json()["items"]
        assert len(jobs) == len(peers) and all(j["source_retained"] and not j["source_window_unknown"]
                                               and j["last_seen_at"] == first for j in jobs)
        assert "Source check skipped" in client.get("/companies/peer00").text
        now += timedelta(minutes=14, seconds=59)
        assert not scan(catch_up=True)["published"] and calls == ["challenge"]
        now += timedelta(seconds=1)
        result = scan(catch_up=True)
        assert result["published"] and result["boards_total"] == inventory.RECOVERY_LIMIT and not result["new_jobs"]
        assert calls[1:] == (["peer00"] if second_challenge else [b["slug"] for b in cluster[1:-1]])
        latest = client.get("/healthz").json()["indexing"]["inventory"]
        assert latest["last_sweep_at"] == version["last_sweep_at"] and latest["next_recovery_at"] is None
        assert latest["coverage"]["workday"]["total"] == len(cluster)
        assert latest["failed_boards"] == (2 if second_challenge else 1)
        assert latest["skipped_boards"] == (len(peers) - 1 if second_challenge else 1)
        assert not scan(catch_up=True)["published"]
        with shared.read_tx() as tx:
            assert not tx.one("SELECT 1 FROM job_observations WHERE disappeared_at IS NOT NULL OR reappearance_count>0")
            assert not tx.one("SELECT 1 FROM board_refresh_v1 WHERE recovery_pending=1")
            assert tx.one("SELECT COUNT(*) AS n FROM job_observations WHERE ats_type='workday' AND first_seen_at=?",
                          (first,))["n"] == len(peers)
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "third-owner.db"))
    with TestClient(app) as client:
        assert client.get("/healthz").json()["indexing"]["inventory"] == latest
        now += timedelta(minutes=16)
        assert not scan(catch_up=True)["published"]
        assert client.get("/healthz").json()["indexing"]["inventory"]["revision"] == 2


def test_challenge_pause_outlives_rejected_publication(shared, monkeypatch):
    source = dict(name="Challenge", slug="challenge", ats_type="workday",
                  url="https://challenge.wd1.myworkdayjobs.com/wday/cxs/challenge/Site/jobs")
    monkeypatch.setattr(live, "load_public_catalog", lambda *_: [source])
    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    denied = httpx.Response(403, headers={"cf-mitigated": "challenge"}, request=httpx.Request("POST", source["url"]))
    send = AsyncMock(return_value=denied)
    monkeypatch.setattr(wd, "_post", send)

    with TestClient(app):
        with monkeypatch.context() as scoped:
            def reject(*args, **kwargs):
                raise TimeoutError("synthetic rollback")

            scoped.setattr(history, "sync_board_batch_to_history", reject)
            assert not asyncio.run(crawl(lambda _: pytest.fail()))["published"]
        with shared.read_tx() as tx:
            assert not tx.one("SELECT 1 FROM board_crawl_state")
            assert tx.one("SELECT cluster FROM crawl_pauses_v1")["cluster"] == "wd1"
        result = asyncio.run(crawl(lambda _: pytest.fail()))
        assert result["boards_skipped"] == 1 and not result["boards_err"] and send.await_count == 1


def test_scheduler_recovers_due_skip_without_waiting_for_full_scan(shared, monkeypatch):
    from jobos import inventory

    async def exercise():
        db = history.get_history_db()
        earlier = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=2)
        with inventory._claim(db) as owner:
            owner.pause("greenhouse", "", history._stamp(earlier + timedelta(minutes=1)))
        with monkeypatch.context() as previous:
            previous.setattr(live, "utc_now", lambda: history._stamp(earlier))
            result = await crawl(lambda _: pytest.fail("premature request"), policy=CrawlPolicy(utc=lambda: earlier))
        assert result["published"] and result["boards_skipped"] == 1
        original = live.refresh_live_index
        finished = asyncio.Event()
        scopes = []

        async def scheduled(*, owner, **kwargs):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=postings(1))),
                                         trust_env=False) as client:
                result = await original(owner=owner, client=client, **kwargs)
            scopes.append(result["scope"])
            finished.set()
            return result

        monkeypatch.setattr(inventory, "POLL_SECONDS", .05)
        monkeypatch.setattr(live, "refresh_live_index", scheduled)
        task = asyncio.create_task(live.live_index_background_loop(interval_hours=6, snapshot_age=120))
        try:
            await asyncio.wait_for(finished.wait(), 5)
            version = live.LIVE_INDEX_STATE["inventory"]
            assert scopes == ["catch_up"] and version["revision"] == 2
            assert version["last_sweep_at"] == history._stamp(earlier) and version["next_recovery_at"] is None
            assert version["complete_boards"] == 1 and not version["skipped_boards"]
        finally:
            task.cancel()
            await task

    with TestClient(app) as client:
        asyncio.run(exercise())
        check_inventory(client, 1)


def test_follower_source_warning_matches_owner_and_zero_is_authoritative(shared, monkeypatch, tmp_path):
    from jobos.saas import alerts

    monkeypatch.setattr(live, "load_public_catalog", lambda *_: [board("fixture"), board("missing")])
    with TestClient(app) as client:
        asyncio.run(crawl(lambda _: httpx.Response(200, json=postings(1))))
        asyncio.run(crawl(lambda req: httpx.Response(404) if "missing" in req.url.path else httpx.Response(200, json=postings(2))))
        health = client.get("/healthz").json()
        assert not health["ok"] and health["ready"] and health["status"] == "degraded"
        assert health["warnings"] == ["board_errors"] and not health["launch_blockers"]
        assert health["active_jobs"] == 3 and len(alerts._fresh_jobs()) == 2
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "other.db"))
    with TestClient(app) as client:
        follower = client.get("/healthz").json()
        for key in ("issues", "warnings", "launch_blockers", "ready", "ok", "active_jobs"):
            assert follower[key] == health[key]
        assert follower["indexing"]["inventory"] == health["indexing"]["inventory"]
        assert len(alerts._fresh_jobs()) == 2
        asyncio.run(crawl(lambda _: httpx.Response(404)))
        bad = client.get("/healthz").json()
        assert bad["active_jobs"] == 3 and bad["ready"] and not bad["ok"]
        assert not bad["indexing"]["inventory"]["synchronized"]
        assert bad["indexing"]["inventory"]["last_successful_check_at"] is None and not alerts._fresh_jobs()
        asyncio.run(crawl(lambda _: httpx.Response(200, json=postings(0))))
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "index.db"))
    with TestClient(app) as client:
        assert client.get("/api/jobs").json()["total"] == 0
        assert client.get("/readyz").status_code == 503 and client.get("/livez").status_code == 200


def test_same_second_equal_count_replaces_only_the_committed_view(shared, monkeypatch, tmp_path):
    from jobos import inventory

    stamp = history._stamp(datetime.now(UTC) - timedelta(minutes=1))
    monkeypatch.setattr(live, "utc_now", lambda: stamp)
    with TestClient(app):
        refresh(1)
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "reader.db"))
    with TestClient(app) as client:
        previous = client.get("/api/jobs").headers["etag"]
        assert client.get("/api/jobs?q=Engineer").json()["total"] == 1
        with monkeypatch.context() as writer:
            writer.setenv("JOBOS_DB_PATH", str(tmp_path / "index.db"))
            # Another writer process has its own SQLite cache, state and immutable snapshot.
            writer.setattr(live, "LIVE_INDEX_STATE", {**live.LIVE_INDEX_STATE})
            writer.setattr(seo, "LIVE_INDEX_STATE", live.LIVE_INDEX_STATE)
            writer.setattr(seo, "_SNAPSHOT", None)
            replacement = postings(1)
            replacement["jobs"][0]["title"] = "Product Designer"
            asyncio.run(crawl(lambda _: httpx.Response(200, json=replacement)))
        assert client.get("/api/jobs", headers={"If-None-Match": previous}).status_code == 304
        with monkeypatch.context() as fault:
            def reject(_):
                raise TimeoutError("synthetic local render failure")

            fault.setattr(seo, "build_seo_snapshot", reject)
            with pytest.raises(TimeoutError):
                inventory.follow(shared)
        check_inventory(client, 1)
        assert live.LIVE_INDEX_STATE["inventory"]["revision"] == 1
        inventory.follow(shared)
        assert live.LIVE_INDEX_STATE["inventory"]["revision"] == 2
        changed = client.get("/api/jobs", headers={"If-None-Match": previous})
        assert changed.status_code == 200 and changed.json()["items"][0]["title"] == "Product Designer"
        assert client.get("/api/jobs?q=Engineer").json()["total"] == 0
        assert client.get("/api/jobs?q=Designer").json()["total"] == 1
        assert "Product Designer" in client.get("/companies/fixture").text
        assert "Product Designer" in client.get("/api/feed.xml").text


def test_follower_retains_unattempted_board_priority_on_takeover(shared, monkeypatch, tmp_path):
    from jobos import inventory

    async def exercise():
        turn = asyncio.Event()
        priorities = []

        async def scheduled(*, priority_boards, owner):
            assert owner.active
            priorities.append(priority_boards)
            turn.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(live, "initial_crawl_delay", lambda *a, catalog_complete=True: 3600 if catalog_complete else 0)
        monkeypatch.setattr(live, "refresh_live_index", scheduled)
        monkeypatch.setattr(inventory, "POLL_SECONDS", .01)
        task = asyncio.create_task(live.live_index_background_loop(snapshot_age=0, missing_boards=frozenset({"Added"})))
        try:
            await asyncio.wait_for(turn.wait(), 5)
            assert priorities == [frozenset({"Added"})]
        finally:
            task.cancel()
            await task

    with TestClient(app):
        refresh(1)
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "reader.db"))
    monkeypatch.setattr(live, "load_public_catalog", lambda *_: [board("fixture"), board("added")])
    with TestClient(app) as client:
        with monkeypatch.context() as writer:
            writer.setenv("JOBOS_DB_PATH", str(tmp_path / "index.db"))
            writer.setattr(live, "LIVE_INDEX_STATE", {**live.LIVE_INDEX_STATE})
            writer.setattr(seo, "LIVE_INDEX_STATE", live.LIVE_INDEX_STATE)
            writer.setattr(seo, "_SNAPSHOT", None)
            writer.setattr(live, "load_public_catalog", lambda *_: [board("fixture")])
            refresh(2)
        asyncio.run(exercise())
        assert client.get("/api/jobs").json()["total"] == 2


def test_scheduler_competition_cancel_and_takeover(shared, monkeypatch):
    from jobos import inventory

    async def compete():
        entered, complete = asyncio.Event(), asyncio.Event()
        owners = []
        original = live.refresh_live_index

        async def controlled_refresh(*, owner, **kwargs):
            owners.append(owner)
            if len(owners) == 1:
                entered.set()
                await asyncio.Event().wait()
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=postings(1))),
                                         trust_env=False) as client:
                result = await original(owner=owner, client=client, **kwargs)
            complete.set()
            return result

        monkeypatch.setattr(live, "initial_crawl_delay", lambda *a, **kw: 0)
        monkeypatch.setattr(live, "refresh_live_index", controlled_refresh)
        monkeypatch.setattr(inventory, "POLL_SECONDS", .05)
        first = asyncio.create_task(live.live_index_background_loop())
        await asyncio.wait_for(entered.wait(), 5)
        second = asyncio.create_task(live.live_index_background_loop())
        try:
            await asyncio.sleep(.2)
            assert len(owners) == 1
            first.cancel()
            await first
            await asyncio.wait_for(complete.wait(), 10)
            assert len(owners) == 2 and not owners[0].active and owners[1].active
        finally:
            first.cancel()
            second.cancel()
            await asyncio.gather(first, second)
        assert not owners[1].active

    with TestClient(app) as client:
        asyncio.run(compete())
        check_inventory(client, 1)
        assert live.LIVE_INDEX_STATE["inventory"]["revision"] == 1


def subscribe_fixture(db):
    from jobos.saas import data, email
    from jobos.saas.storage import iso_now

    account = data.sign_in(db, "https://fixture.test", "synthetic")["account_id"]
    data.update_profile(db, account, 1, {"inbox_enabled": True})
    data.create_scout(db, account, {"required": "engineer"})
    address = "guest@example.test"
    with db.tx() as tx:
        tx.run("INSERT INTO email_alerts(id,email,email_hash,scope_type,scope_value,verified_at,unsub_token_hash,"
               "created_at,recipient_hash) VALUES (?,?,?,?,?,?,?,?,?)",
               ("a", address, data.token_hash(address), "company", "Fixture", iso_now(), "stop",
                iso_now(), email.canonical_email_hash(address)))
    return account


@pytest.mark.parametrize("cold", [True, False])
def test_retitled_return_keeps_native_identity_and_notification_markers(shared, monkeypatch, tmp_path, cold):
    from jobos import inventory
    from jobos.saas import data, email

    sent = []
    monkeypatch.setattr(email, "send", lambda *a, **kw: sent.append(1))
    feed = postings(1)
    feed["jobs"][0].update(id=7, title="Engineer", absolute_url="https://jobs.example.test/fixture/jobs/7")

    def observe(client):
        result = asyncio.run(crawl(lambda _: httpx.Response(200, json=feed)))
        assert result["published"]
        db = history.get_history_db()
        db.email = email.Config("resend", "fixture@example.test", key="re_fixture")
        with db.tx() as tx:
            tx.run("UPDATE scouts SET last_checked_at=NULL")
        with inventory._claim(db) as owner:
            inventory.notify(owner, timedelta(), live.LIVE_INDEX_STATE)
        [job] = client.get("/api/jobs").json()["items"]
        return job

    with TestClient(app) as client:
        account = subscribe_fixture(history.get_history_db())
        before = observe(client)
        assert len(sent) == 1
        assert asyncio.run(crawl(lambda _: httpx.Response(200, json=postings(0))))["published"]
    if cold:
        monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "new-owner.db"))
    feed["jobs"][0]["title"] = "Senior Engineer"
    with TestClient(app) as client:
        after = observe(client)
        assert after["job_hash"] == before["job_hash"] and after["first_seen_at"] == before["first_seen_at"]
        assert after["title"] == "Senior Engineer" and after["reappearance_count"] == 1 and not after["is_new_this_run"]
        assert len(sent) == 1 and data.account_summary(history.get_history_db(), account)["counts"]["unread"] == 0
    with shared.read_tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM email_alert_sent")["n"] == 1
        assert tx.one("SELECT COUNT(*) AS n FROM scout_seen")["n"] == 1


@pytest.mark.parametrize("case", ["marker_zero", "rollback", "handoff", "stale", "current"])
def test_first_due_notifications_require_current_coordinated_checks(shared, monkeypatch, tmp_path, case):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from jobos import inventory
    from jobos.saas import alerts, data, email

    now = datetime.now(UTC).replace(microsecond=0)
    checked = now - timedelta(hours=13 if case == "stale" else 1)
    job = dict(title="Engineer", location="Pune", external_job_id="1", url="https://jobs.example.test/1",
               first_published_at=history._stamp(checked - timedelta(hours=1)))
    monkeypatch.setenv("JOBOS_REFRESH_HOURS", "6")
    monkeypatch.setenv("SAAS_INBOX_FIRST_DELAY_SECONDS", "0")
    monkeypatch.setattr(live, "load_public_catalog", lambda *_: [board("fixture"), board("peer")])
    sent = []
    monkeypatch.setattr(email, "send", lambda *args, **kwargs: sent.append(1))

    async def fetch(client, sem, source, policy):
        return (source, [job], True) if source["slug"] == "fixture" else (source, [], False)

    def legacy_check():
        # A v7 rollback can advance one source without updating its sweep metadata or the revision.
        stamp = history._stamp(now - timedelta(minutes=10))
        with shared.tx() as tx:
            tx.run("UPDATE board_crawl_state SET last_checked_at=?, last_ok_at=? WHERE company_slug='fixture'",
                   (stamp, stamp))

    monkeypatch.setattr(live, "_fetch_single_board", fetch)
    with TestClient(app), monkeypatch.context() as previous:
        previous.setattr(live, "utc_now", lambda: history._stamp(checked))
        if case == "marker_zero":
            batch = [(board("fixture"), [job], True)]
            live._persist_batch_results(batch)
            history.sync_board_batch_to_history(shared, batch)
        else:
            assert asyncio.run(live.refresh_live_index())["published"]
    if case == "rollback":
        legacy_check()
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "successor.db"))
    with TestClient(app) as client, monkeypatch.context() as scheduler:
        db = history.get_history_db()
        db.email = email.Config("fake", "from@example.test")
        account = subscribe_fixture(db)
        with db.tx() as tx:
            tx.run("UPDATE scouts SET baseline_done=1")
        if case == "handoff":
            legacy_check()
        assert client.get("/api/jobs").json()["total"] == len(alerts._fresh_jobs()) == 1
        initial = int(case != "marker_zero")
        ticks = []
        elapsed = 0

        async def advance(seconds):
            nonlocal elapsed
            ticks.append((live.LIVE_INDEX_STATE["inventory"]["revision"], len(sent),
                          data.account_summary(db, account)["counts"]["unread"]))
            if len(ticks) == 3:
                raise asyncio.CancelledError
            elapsed += seconds

        # A due tick, a sweep with fake feeds five seconds later, then one more poll.
        timer = SimpleNamespace(**vars(asyncio))
        timer.get_running_loop = lambda: SimpleNamespace(time=lambda: elapsed)
        timer.sleep = advance
        notify = Mock(wraps=inventory.notify)
        scheduler.setattr(inventory, "notify", notify)
        scheduler.setattr(live, "asyncio", timer)
        scheduler.setattr(server.saas, "RUNTIME", SimpleNamespace(ready=True, db=db))
        asyncio.run(live.live_index_background_loop())
        early = int(case == "current")
        assert ticks == [(initial, early, early), (initial + 1, 1, 1), (initial + 1, 1, 1)]
        notify.assert_called_once()


def test_owner_notifications_are_deduplicated_and_not_public_counters(shared, monkeypatch):
    from jobos import analytics, inventory
    from jobos.saas import data, email
    from jobos.saas.config import SaasConfig
    from jobos.saas.routes import Runtime

    captured = []
    monkeypatch.setattr(email, "send", lambda *a, **kw: captured.append(1))
    with TestClient(app, base_url="https://testserver") as client:
        db = history.get_history_db()
        db.email = email.Config("resend", "fixture@example.test", key="re_fixture")
        account = subscribe_fixture(db)

        def run():
            with inventory._claim(db) as lease:
                assert lease
                inventory.notify(lease, timedelta(), live.LIVE_INDEX_STATE)

        refresh(1)
        run()
        assert len(captured) == 1 and data.account_summary(db, account)["counts"]["unread"] == 0
        with db.tx() as tx:
            tx.run("UPDATE scouts SET last_checked_at=NULL")
        refresh(2)
        run()
        run()
        assert len(captured) == 2 and data.account_summary(db, account)["counts"]["unread"] == 1
        with shared.read_tx() as tx:
            assert tx.one("SELECT COUNT(*) AS n FROM email_alert_sent")["n"] == 2
            assert tx.one("SELECT COUNT(*) AS n FROM inbox_items")["n"] == 1
            assert tx.one("SELECT SUM(count) AS n FROM public_daily_events WHERE event_name='inventory_publications'")["n"] == 2
        config = SaasConfig("https://fixture.test", "test", "test", "https://testserver", db._url)
        runtime = Runtime(db=db, config=config, provider=object())
        assert "inventory_publications" not in runtime.event_totals()
        assert "inventory_publications" not in analytics.query_admin_metrics(db, 1)["summary"]
        assert client.post("/api/events", headers={"Origin": "https://testserver"},
                           json={"event": "inventory_publications"}).status_code == 400
        assert "events" not in client.get("/api/stats/live?summary=true").json()
        assert "inventory_publications" not in client.get("/api/stats/live").json()["events"]

        now = datetime.now(UTC).replace(microsecond=0)
        with inventory._claim(db) as lease:
            lease.pause("greenhouse", "", history._stamp(now + timedelta(minutes=1)))
        skipped = asyncio.run(crawl(lambda _: pytest.fail(), policy=CrawlPolicy(utc=lambda: now)))
        assert skipped["boards_skipped"] == 1 and not skipped["boards_err"]
        run()
        now += timedelta(minutes=1)
        recovered = asyncio.run(crawl(lambda _: httpx.Response(200, json=postings(2)),
                                      policy=CrawlPolicy(utc=lambda: now), catch_up=True))
        assert recovered["published"] and not recovered["new_jobs"]
        with db.tx() as tx:
            tx.run("UPDATE scouts SET last_checked_at=NULL")
        run()
        assert len(captured) == 2 and data.account_summary(db, account)["counts"]["unread"] == 1


def test_expired_unverified_roles_stay_in_history_not_in_a_subset_of_readers(shared, monkeypatch, tmp_path):
    from jobos import inventory
    from jobos.saas import alerts

    now = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=5)
    window = dict(name="Window", slug="window", ats_type="workday",
                  url="https://window.wd1.myworkdayjobs.com/wday/cxs/window/Site/jobs")
    missing, healthy = board("missing"), board("healthy")
    monkeypatch.setattr(live, "load_public_catalog", lambda *_: [window, missing, healthy])
    shared.migrate()

    def role(key):
        return dict(title=f"Engineer {key}", location="Pune", external_job_id=key,
                    url=f"https://jobs.example.test/role/{key}", first_published_at=history._stamp(now - timedelta(hours=85)))

    for path in ("writer", "warm"):
        monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / f"{path}.db"))
        live.initialize_public_index()
        for hours, batch in (
            (80, [(window, [role(k) for k in "ABC"], True), (missing, [role("M")], True)]),
            (71, [({**window, "truncated": True}, [role(k) for k in "BC"], True)]),
        ):
            stamp = now - timedelta(hours=hours)
            with monkeypatch.context() as prior:
                prior.setattr(live, "utc_now", lambda stamp=stamp: history._stamp(stamp))
                live._persist_batch_results(batch)
                if path == "writer":
                    history.sync_board_batch_to_history(shared, batch, now=stamp)

    async def fixtures(client, sem, source, policy):
        if source == window:
            return {**source, "truncated": True}, [role("C")], True
        if source == missing:
            return source, [], False
        return source, [role("H")], True

    monkeypatch.setattr(live, "_fetch_single_board", fixtures)
    observed = []

    def visible(client):
        items = client.get("/api/jobs").json()["items"]
        roles = {j["url"].split("/")[-1]: j["source_retained"] for j in items}
        rss = ET.fromstring(client.get("/api/feed.xml?freshness=all").content)
        assert {i.findtext("link").split("/")[-1] for i in rss.findall("./channel/item")} == set(roles)
        assert client.get("/api/companies/window").json()["total_open"] == len(set("ABC") & roles.keys())
        assert client.get("/api/jobs?q=Engineer").json()["total"] == len(roles)
        assert not alerts._fresh_jobs()
        return roles

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return now + timedelta(hours=2)

    for path in ("writer", "warm", "cold"):
        monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / f"{path}.db"))
        with TestClient(app) as client:
            if path == "writer":
                assert asyncio.run(crawl(lambda _: pytest.fail("unexpected request")))["published"]
            version = client.get("/healthz").json()["indexing"]["inventory"]
            assert version["synchronized"] and version["revision"] == 1
            observed.append(visible(client))
            with monkeypatch.context() as shifted:
                shifted.setattr(inventory, "datetime", Later)
                shifted.setattr(history, "datetime", Later)
                assert "inventory_unsynchronized" in client.get("/healthz").json()["launch_blockers"]
                inventory.follow(shared)
                assert visible(client) == {"C": 0, "H": 0}
                assert client.get("/healthz").json()["indexing"]["inventory"]["revision"] == 1
            with closing(get_conn()) as conn:
                assert not conn.execute("SELECT 1 FROM jobs WHERE status='CLOSED'").fetchone()
    with shared.read_tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM job_observations WHERE disappeared_at IS NULL")["n"] == 5
        assert not tx.one("SELECT 1 FROM job_observations WHERE disappeared_at IS NOT NULL")
    assert observed == [{"B": 1, "C": 0, "H": 0}] * 3
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "late-cold.db"))
    monkeypatch.setattr(inventory, "datetime", Later)
    monkeypatch.setattr(history, "datetime", Later)
    with TestClient(app) as client:
        assert visible(client) == {"C": 0, "H": 0}
        assert client.get("/healthz").json()["indexing"]["inventory"]["revision"] == 1

        async def recovered(client, sem, source, policy):
            keys = "ABC" if source == window else "M" if source == missing else "H"
            return source, [role(k) for k in keys], True

        monkeypatch.setattr(live, "_fetch_single_board", recovered)
        monkeypatch.setattr(live, "utc_now", lambda: history._stamp(Later.now(UTC)))
        result = asyncio.run(crawl(lambda _: pytest.fail("unexpected request")))
        assert result["published"] and result["new_jobs"] == 0
        assert visible(client) == dict.fromkeys("ABCMH", 0)
        assert client.get("/api/jobs?only_new=true").json()["total"] == 0
        with shared.read_tx() as tx:
            assert tx.one("SELECT COUNT(*) AS n FROM job_observations WHERE disappeared_at IS NULL"
                          " AND reappearance_count=0")["n"] == 5
