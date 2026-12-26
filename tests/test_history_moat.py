"""Only synthetic employers, local index files and disposable history databases."""

import asyncio
import json
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from time import perf_counter
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from jobos import checker, history, live_index as live, scanner, seo
from jobos.bootstrap import norm_name
from jobos.db import get_conn
from jobos.saas import storage
from jobos.server import app
from storage_fixtures import empty_db as empty_db, live_env as live_env

BOARD = next(b for b in live.load_public_catalog() if b["name"] == "Stripe")
NOW = datetime.now(UTC).replace(microsecond=0)


def _role(key, title="Software Engineer", location="Bengaluru"):
    return dict(title=title, location=location, external_job_id=str(key),
                url=f"https://job-boards.greenhouse.io/stripe/jobs/{key}")


def _sync(db, jobs, when, monkeypatch, *, ok=True, partial=False):
    with monkeypatch.context() as m:
        m.setattr(live, "utc_now", lambda: history._stamp(when))
        batch = [({**BOARD, "truncated": partial}, jobs, ok)]
        live._persist_batch_results(batch)
        return history.sync_board_batch_to_history(db, batch, now=when)


def test_verified_catalog_and_indiana():
    boards = live.load_public_catalog()
    assert len({norm_name(b["name"]) for b in boards}) == len({(b["ats_type"], b["slug"].lower()) for b in boards}) == 314
    assert [b["name"] for b in boards if b.get("link_only")] == ["Coursera"]
    assert Counter(b["ats_type"] for b in boards if not b.get("link_only")) == dict(
        greenhouse=165, ashby=82, lever=19, smartrecruiters=12, workday=35)
    for loc in ("Indianapolis, IN", "Indiana - Virtual", "Greenfield, IN", "Indiana, IN", "Indio, CA"):
        assert not scanner.INDIA_LOC_RE.search(loc)
    assert scanner.classify_region("Indianapolis, IN") == "US"
    assert all(scanner.classify_region(s) == "India" for s in ("IN", "Hyderabad, IN", "Pune", "Bangalore, India"))
    data = {"content": [{"id": 72, "name": "Engineer", "location": {"city": "Kochi", "country": "IN"}}]}
    [job] = scanner.parse_jobs_from_response("smartrecruiters", {"slug": "Test"}, json.dumps(data), 200)
    assert job["external_job_id"] == "72" and scanner.classify_region(job["location"]) == "India"
    for ats, data in (
        ("greenhouse", {"jobs": [{"title": "Engineer", "absolute_url": "https://example.test/jobs?gh_jid=72"}]}),
        ("ashby", {"jobs": [{"title": "Engineer", "jobUrl": "https://jobs.ashbyhq.com/test/72", "id": "72"}]}),
        ("lever", [{"text": "Engineer", "hostedUrl": "https://jobs.lever.co/test/72", "id": "72"}]),
    ):
        [job] = scanner.parse_jobs_from_response(ats, {"slug": "test"}, json.dumps(data), 200, strict=True)
        assert job["external_job_id"] == "72"


def test_invalid_postgres_text_rejects_the_whole_board():
    data = {"jobs": [{"title": "Engineer", "id": "12\x003", "absolute_url": _role(123)["url"]}]}
    with pytest.raises(ValueError, match="Invalid ATS payload"):
        scanner.parse_jobs_from_response("greenhouse", BOARD, json.dumps(data), 200, strict=True)


def test_v5_upgrade_and_lineage_seats_and_heartbeat(empty_db, live_env, monkeypatch):
    db = empty_db
    with monkeypatch.context() as m:
        m.setattr(storage, "SCHEMA_VERSION", 5)
        assert db.migrate() == 5
        with db.tx() as tx:
            tx.run("INSERT INTO discovered_boards VALUES ('greenhouse','fixture',3,'2026-01-01')")
    assert db.migrate() == db.migrate() == 7
    live.initialize_public_index([BOARD])
    start = NOW - timedelta(days=40)
    first = _role(1, "Software Engineer - Req #4567", "Bengaluru (Hybrid)")
    assert _sync(db, [first], start, monkeypatch) == 1
    assert _sync(db, [first], start + timedelta(hours=6), monkeypatch) == 0
    assert _sync(db, [first], start + timedelta(days=1), monkeypatch) == 1
    assert _sync(db, [first, _role(2)], start + timedelta(days=2), monkeypatch) == 2
    for ok, partial in ((False, False), (True, True)):
        _sync(db, [], start + timedelta(days=3), monkeypatch, ok=ok, partial=partial)
        with db.read_tx() as tx:
            assert not tx.all("SELECT * FROM job_observations WHERE disappeared_at IS NOT NULL")
    _sync(db, [_role(2), _role(3), _role(4)], NOW - timedelta(hours=4), monkeypatch)
    with db.read_tx() as tx:
        obs = {r["external_job_id"]: r for r in tx.all("SELECT * FROM job_observations")}
        assert tx.one("SELECT check_count FROM discovered_boards")["check_count"] == 3
    assert obs["1"]["superseded_by_external_id"] == "3"
    assert obs["3"]["lineage_first_seen_at"] == history._stamp(start)
    assert not obs["2"]["lineage_repost_count"] and not obs["4"]["lineage_repost_count"]
    _sync(db, [_role(2), _role(4)], NOW - timedelta(hours=2), monkeypatch)
    _sync(db, [_role(2), _role(3), _role(4)], NOW, monkeypatch)
    with db.read_tx() as tx:
        assert tx.one("SELECT reappearance_count,lineage_repost_count FROM job_observations WHERE external_job_id='3'") == {
            "reappearance_count": 1, "lineage_repost_count": 1}
    history.compute_and_store_daily_metrics(db, now=NOW)
    assert seo.rebuild_seo_snapshot().companies["stripe"].median_time_to_close_days is None


def test_observed_age_never_becomes_publication_and_earliest_date_survives(empty_db, live_env, monkeypatch, tmp_path):
    db = empty_db
    db.migrate()
    live.initialize_public_index([BOARD])
    earlier = NOW - timedelta(days=8)
    role = dict(_role(2), first_published_at=earlier.isoformat(), updated_at=earlier.isoformat())
    _sync(db, [_role(1), role], earlier, monkeypatch)
    role.update(first_published_at=NOW.isoformat(), updated_at=NOW.isoformat(), title="Senior Software Engineer")
    _sync(db, [_role(1), role], NOW, monkeypatch)
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "restored.db"))
    live.initialize_public_index([BOARD])
    assert history.hydrate_sqlite_from_history(db, now=NOW + timedelta(hours=1)) == 3600
    assert live.initial_crawl_delay(6, 3600) == 18000
    assert live.initial_crawl_delay(6, 14400) == live.initial_crawl_delay(6, None) == 5
    assert history.hydrate_sqlite_from_history(db) is None
    with closing(get_conn()) as conn:
        unknown, dated = conn.execute("SELECT * FROM jobs ORDER BY external_job_id").fetchall()
        assert unknown["days_open"] is None and not unknown["date_known"] and not unknown["first_published_at"]
        assert dated["days_open"] == 8 and dated["first_published_at"] == history._stamp(earlier)
        assert dated["updated_at_changes"] == 1 and dated["title"] == role["title"]
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "stale.db"))
    live.initialize_public_index([BOARD])
    assert history.hydrate_sqlite_from_history(db, now=NOW + timedelta(hours=73)) is None


def test_empty_boot_is_indexing_before_scheduled_crawl(live_env, monkeypatch):
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "0")
    monkeypatch.setitem(live.LIVE_INDEX_STATE, "running", False)
    refresh = AsyncMock()
    monkeypatch.setattr(live, "refresh_live_index", refresh)
    with TestClient(app) as client:
        for path in ("/api/report", "/report/card.png", "/report/badge.svg", "/api/companies/stripe"):
            response = client.get(path)
            assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
        assert client.get("/api/stats/live").json()["index_state"] == "indexing"
    refresh.assert_not_awaited()
    assert not live.LIVE_INDEX_STATE["running"]

    live._persist_batch_results([(BOARD, [_role(1)], True)])
    with TestClient(app) as client:
        stats = client.get("/api/stats/live").json()
        assert stats["index_state"] == "ready" and not stats["indexing"]["running"]
        assert client.get("/api/report").status_code == 200


def test_warm_boot_crawls_new_catalog_boards_promptly(empty_db, live_env, tmp_path, monkeypatch):
    empty_db.migrate()
    live.initialize_public_index([BOARD])
    _sync(empty_db, [_role(1)], NOW - timedelta(hours=1), monkeypatch)
    added = next(b for b in live.load_public_catalog() if b["name"] == "Salesforce")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "0")
    monkeypatch.setenv("JOBOS_REFRESH_HOURS", "6")
    monkeypatch.setenv("GHOSTLESS_HISTORY_DATABASE_URL", empty_db._url)
    monkeypatch.setattr(live, "refresh_live_index", AsyncMock())
    original_delay = live.initial_crawl_delay
    delays = []

    def capture_delay(*args, **kwargs):
        delay = original_delay(*args, **kwargs)
        delays.append(delay)
        return delay

    monkeypatch.setattr(live, "initial_crawl_delay", capture_delay)
    for catalog in ([BOARD], [BOARD, added]):
        monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / f"warm-{len(catalog)}.db"))
        monkeypatch.setattr(live, "load_public_catalog", lambda catalog=catalog: catalog)
        with TestClient(app) as client:
            assert client.get("/api/report").status_code == 200
            stats = client.get("/api/stats/live").json()
            assert stats["indexing"]["hydrated_from_history"] and stats["index_state"] == "ready"
            assert client.get("/api/jobs").json()["total"] == 1
    assert delays[0] > 4 * 3600 and delays[1] == 5


def test_warm_boot_and_published_history(live_env, monkeypatch, tmp_path):
    with TestClient(app) as client:
        db = history.get_history_db()
        start = NOW - timedelta(days=41)
        initial = [_role(i, f"Software Engineer {i}") for i in range(12)]
        for day in range(7):
            at = start + timedelta(days=day)
            _sync(db, initial, at, monkeypatch)
            history.compute_and_store_daily_metrics(db, now=at)
        current = [_role(i, f"Software Engineer {i}") for i in range(12, 24)]
        _sync(db, current, NOW - timedelta(days=8), monkeypatch)
        for day in range(7, 0, -1):
            at = NOW - timedelta(days=day)
            _sync(db, current, at, monkeypatch)
            history.compute_and_store_daily_metrics(db, now=at)
        replacement = dict(_role(42, "Software Engineer 12"), first_published_at=NOW.isoformat())
        _sync(db, [replacement, *current[1:]], NOW, monkeypatch)
        history.compute_and_store_daily_metrics(db, now=NOW)
        seo.rebuild_seo_snapshot()
        assert client.get("/api/companies/stripe").json()["closed_90d_count"] == 13
        assert "Median time-to-close" in client.get("/companies/stripe").text
        assert "<polyline" in client.get("/report").text
        assert client.get("/api/report").json()["fastest_closing"][0][0] == "stripe"
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "warm.db"))
    checker._cache.clear()
    monkeypatch.setattr(checker, "_fetch", lambda _: {"id": 42, "title": replacement["title"], "first_published": NOW.isoformat()})
    before = perf_counter()
    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200
        assert client.get("/healthz").json()["indexing"]["hydrated_from_history"]
        elapsed = perf_counter() - before
        print(f"Cold local process fixture: {elapsed:.3f}s")
        assert elapsed < 2
        jobs = client.get("/api/jobs").json()["items"]
        restored = next(j for j in jobs if j["url"] == replacement["url"])
        assert restored["observed_days"] >= 8 and restored["relisted_count"] == 1
        assert restored["company_median_close_days"] == 33
        path = "/check/greenhouse/stripe/42"
        assert "Relisted 1×" in client.get(path).text
        assert client.get(path + "/card.png").content.startswith(b"\x89PNG")
        assert client.post("/api/check-url", json={"url": replacement["url"]},
                           headers={"Origin": "https://testserver"}).json()["history"]["lineage_repost_count"] == 1


def test_crawl_sync_and_history_outage_preserve_live_index(live_env, monkeypatch, tmp_path):
    file = tmp_path / "boards.json"
    file.write_text(json.dumps({"boards": [BOARD]}), encoding="utf-8")

    async def crawl():
        payload = {"jobs": [{"title": "Engineer", "id": 123, "absolute_url": _role(123)["url"]}]}
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))) as c:
            return await live.refresh_live_index(client=c, catalog_path=file)

    with TestClient(app) as client:
        assert asyncio.run(crawl())["jobs_indexed"] == 1
        assert history.lookup_job_history("greenhouse", "stripe", "123")["observed_days"] == 0
        monkeypatch.setattr(history, "sync_board_batch_to_history", lambda *_: (_ for _ in ()).throw(TimeoutError()))
        assert asyncio.run(crawl())["boards_ok"] == 1
        assert client.get("/api/jobs").json()["total"] == 1


def test_old_identity_returns_without_chaining_to_expired_seat(live_env, monkeypatch):
    with TestClient(app):
        db = history.get_history_db()
        _sync(db, [_role(1)], NOW - timedelta(days=99), monkeypatch)
        _sync(db, [], NOW - timedelta(days=95), monkeypatch)
        _sync(db, [_role(2)], NOW - timedelta(days=2), monkeypatch)
        _sync(db, [_role(1), _role(2)], NOW, monkeypatch)
        assert history.lookup_job_history("greenhouse", "stripe", "2")["lineage_repost_count"] == 0
        assert history.lookup_job_history("greenhouse", "stripe", "1")["reappearance_count"] == 1
