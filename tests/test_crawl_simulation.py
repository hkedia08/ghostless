"""Seeded, offline fault simulations for the public and self-hosted crawlers."""

import asyncio
import json
import random
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from jobos import live_index as live
from jobos import scanner, seo
from jobos.crawl import COOLDOWN, FAILURE_THRESHOLD, MAX_ATTEMPTS, CrawlPolicy, retry_after
from jobos.db import get_conn
from jobos.server import app

START = datetime(2026, 1, 1, tzinfo=UTC)
LISTING = {"text": "Backend Engineer", "hostedUrl": "https://jobs.lever.co/fixture/one"}


class Simulation:
    def __init__(self):
        self.elapsed = 0.0
        self.delays = []
        self.calls = Counter()
        self.policy = CrawlPolicy(clock=lambda: self.elapsed, utc=self.utc, sleep=self.sleep,
                                  jitter=random.Random(401).uniform)

    def utc(self):
        return START + timedelta(seconds=self.elapsed)

    async def sleep(self, delay):
        self.delays.append(delay)
        self.elapsed += delay

    def handler(self, request):
        slug = request.url.path.split("/")[-1]
        self.calls[slug] += 1
        if slug == "busy" and self.calls[slug] == 1:
            return httpx.Response(429, headers={"Retry-After": "90"})
        if slug == "recover" and self.calls[slug] == 1:
            return httpx.Response(503, headers={"Retry-After": format_datetime(self.utc() + timedelta(seconds=2))})
        if slug == "timeout":
            raise httpx.ReadTimeout("timeout", request=request)
        if slug == "bad":
            return httpx.Response(200, content=b"{")
        if slug == "oversize":
            return httpx.Response(200, content=b" " * (15 * 1024 * 1024 + 1))
        return httpx.Response(200, json=[] if slug == "empty" else [LISTING, LISTING])


def board(slug):
    return {"name": slug, "slug": slug, "ats_type": "lever", "url": f"https://api.lever.co/v0/postings/{slug}"}


@pytest.fixture()
def catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "crawl.db"))
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("SAAS_ENABLED", "0")
    monkeypatch.setattr(live, "LIVE_INDEX_STATE", {**live.LIVE_INDEX_STATE, "by_ats": {}})
    monkeypatch.setattr("jobos.server.LIVE_INDEX_STATE", live.LIVE_INDEX_STATE)
    monkeypatch.setattr("jobos.seo.LIVE_INDEX_STATE", live.LIVE_INDEX_STATE)
    return tmp_path / "boards.json"


def run(catalog, boards, simulation, handler=None):
    catalog.write_text(json.dumps({"boards": boards}), encoding="utf-8")

    async def crawl():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler or simulation.handler)) as client:
            return await live.refresh_live_index(client=client, concurrency=1, catalog_path=catalog, policy=simulation.policy)

    return asyncio.run(crawl())


def test_seeded_retries_recovery_and_public_metrics(catalog):
    boards = [board(s) for s in ("busy", "recover", "timeout", "bad", "oversize", "empty")]
    live.initialize_public_index(boards)
    stored = {"title": "Existing Engineer", "url": "https://jobs.example.test/old"}
    live._persist_batch_results([(b, [stored], True) for b in boards])
    observations = []
    for _ in range(2):
        sim = Simulation()
        result = run(catalog, boards, sim)
        assert result["boards_ok"] == result["boards_err"] == 3
        assert sim.delays[:2] == [5, 2]
        assert .25 <= sim.delays[2] <= .5 <= sim.delays[3] <= 1
        assert sim.calls["oversize"] == sim.calls["empty"] == 1
        assert sim.calls["timeout"] == MAX_ATTEMPTS and sim.calls["bad"] == 2
        with TestClient(app) as client:
            stats = client.get("/healthz").json()["indexing"]["by_ats"]["lever"]
        assert stats == result["by_ats"]["lever"]
        assert stats["boards_ok"] == stats["boards_err"] == 3
        assert stats["retries"] == 5 and stats["parse_errors"] == 3 and stats["avg_duration_ms"] > 0
        assert stats["last_good_at"] == sim.utc().isoformat() and not stats["cooldown_tripped"]
        with closing(get_conn()) as conn:
            rows = conn.execute("SELECT company_name,first_seen_at,first_published_at,days_open FROM jobs WHERE status='NEW'").fetchall()
        assert sorted(r["company_name"] for r in rows) == ["bad", "busy", "oversize", "recover", "timeout"]
        assert all(r["first_seen_at"] and not r["first_published_at"] and r["days_open"] is None for r in rows)
        observations.append((stats, sim.delays, sim.calls))
    assert observations[0] == observations[1]
    assert result["new_jobs"] == 0
    assert retry_after("invalid", START) is None and retry_after("0", START) == 0
    assert retry_after(format_datetime(START + timedelta(hours=1)), START) == 5


def test_outage_isolated_circuit_and_cooldown_recovery(catalog):
    sim = Simulation()
    failed = [board(f"outage{i}") for i in range(14)]
    healthy = [
        {"name": "G", "ats_type": "greenhouse", "url": "https://boards-api.greenhouse.io/v1/boards/g/jobs"},
        {"name": "A", "ats_type": "ashby", "url": "https://api.ashbyhq.com/posting-api/job-board/a"},
        {"name": "S", "ats_type": "smartrecruiters", "url": "https://api.smartrecruiters.com/v1/companies/s/postings"},
    ]
    live.initialize_public_index(failed)
    live._persist_batch_results([(b, [{"title": "Data Engineer", "url": "https://jobs.example.test/one"}], True) for b in failed])

    def handler(req):
        sim.calls[req.url.host] += 1
        if req.url.host == "api.lever.co":
            return httpx.Response(503)
        if req.url.host == "api.smartrecruiters.com":
            return httpx.Response(200, json={"content": [{"id": "42", "name": "Data Engineer", "company": {"identifier": "s"}}]})
        return httpx.Response(200, json={"jobs": [{"title": "Data Engineer", "jobUrl": "https://jobs.example.test/one",
                                                  "absolute_url": "https://jobs.example.test/one"}]})

    result = run(catalog, failed + healthy, sim, handler)
    assert sim.calls["api.lever.co"] == FAILURE_THRESHOLD * MAX_ATTEMPTS
    assert result["boards_ok"] == result["jobs_indexed"] == 3 and result["boards_err"] == FAILURE_THRESHOLD
    stats = result["by_ats"]
    assert stats["lever"]["cooldown_tripped"] and stats["lever"]["skipped"] == len(failed) - FAILURE_THRESHOLD
    assert stats["lever"]["http_statuses"] == {"503": FAILURE_THRESHOLD * MAX_ATTEMPTS}
    assert stats["lever"]["attempted"] == stats["lever"]["failed"] == FAILURE_THRESHOLD
    assert result["boards_skipped"] + result["boards_err"] + result["boards_ok"] == result["boards_total"]
    assert all(stats[b["ats_type"]]["boards_ok"] == 1 for b in healthy)
    with closing(get_conn()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE status='NEW'").fetchone()[0] == len(failed) + 3
        assert tuple(conn.execute("SELECT companies_scanned,feeds_err,feeds_skipped FROM runs").fetchone()) == (6, 3, 11)
        assert conn.execute("SELECT COUNT(*) FROM companies WHERE check_status='skipped' AND fail_streak=0").fetchone()[0] == 11
    sim.elapsed += COOLDOWN

    async def recover():
        async with httpx.AsyncClient(transport=httpx.MockTransport(sim.handler)) as client:
            return await live._fetch_single_board(client, asyncio.Semaphore(1), failed[0], sim.policy)

    assert asyncio.run(recover())[2] and sim.calls["outage0"] == 1


def test_inflight_failures_do_not_seed_the_next_cooldown():
    sim = Simulation()

    async def outage(request):
        await asyncio.sleep(0)  # Let all eight boards start before any failure completes.
        return httpx.Response(503)

    async def exercise():
        sem = asyncio.Semaphore(8)
        async with httpx.AsyncClient(transport=httpx.MockTransport(outage)) as client:
            await asyncio.gather(*(live._fetch_single_board(client, sem, board(str(i)), sim.policy) for i in range(8)))
            state = sim.policy.providers["lever"]
            assert state.boards_err == 8 and state.skipped == 0
            assert state.until > sim.elapsed and state.failures == 0
            sim.elapsed = state.until
            assert not (await live._fetch_single_board(client, sem, board("probe"), sim.policy))[2]
            assert state.failures == 1 and state.until <= sim.elapsed
        async with httpx.AsyncClient(transport=httpx.MockTransport(sim.handler)) as client:
            assert (await live._fetch_single_board(client, sem, board("recovered"), sim.policy))[2]
            assert state.failures == 0 and state.boards_ok == 1

    asyncio.run(exercise())


def test_failed_batch_rolls_back_and_next_refresh_recovers(catalog):
    boards = [board("one"), board("two")]
    live.initialize_public_index(boards)
    with closing(get_conn()) as conn, conn:
        conn.execute("""CREATE TRIGGER fail_batch BEFORE INSERT ON jobs WHEN NEW.company_name='two'
                        BEGIN SELECT RAISE(ABORT,'fixture failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        run(catalog, boards, Simulation())
    assert live.LIVE_INDEX_STATE["last_error"] == "refresh_failed" and not live.LIVE_INDEX_STATE["running"]
    assert live.LIVE_INDEX_STATE["by_ats"]["lever"]["boards_ok"] == 0
    with closing(get_conn()) as conn, conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        conn.execute("DROP TRIGGER fail_batch")
    assert run(catalog, boards, Simulation())["new_jobs"] == 2
    assert run(catalog, boards, Simulation())["new_jobs"] == 0


def test_invalid_listing_encoding_does_not_rollback_other_boards(catalog):
    def handler(request):
        if request.url.path.endswith("/invalid"):
            return httpx.Response(200, content=json.dumps([{**LISTING, "text": "Engineer \ud800"}]))
        return httpx.Response(200, json=[LISTING])

    result = run(catalog, [board("invalid"), board("healthy")], Simulation(), handler)
    assert result["boards_ok"] == result["boards_err"] == result["new_jobs"] == 1
    assert result["by_ats"]["lever"]["parse_errors"] == 2
    with closing(get_conn()) as conn:
        assert conn.execute("SELECT company_name FROM jobs").fetchone()[0] == "healthy"


def test_smartrecruiters_truncation_excludes_newest_page_and_recovers(catalog, monkeypatch):
    boards = [{"name": name, "ats_type": "smartrecruiters", "slug": name,
               "url": f"https://api.smartrecruiters.com/v1/companies/{name}/postings?limit=100"}
              for name in ("Partial", "Complete")]
    live.initialize_public_index(boards)
    retained = {"title": "Software Engineer", "url": "https://jobs.example.test/retained"}
    live._persist_batch_results([(boards[0], [retained], True)])
    calls = []
    now = datetime.now(UTC)

    def handler(request):
        slug = request.url.path.split("/")[-2]
        offset = int(request.url.params["offset"])
        assert request.url.params["limit"] == "100"
        calls.append((slug, offset))
        total = 101 if slug == "Partial" else 12
        days = 1 if slug == "Partial" else 35
        return httpx.Response(200, json={
            "totalFound": total, "offset": offset,
            "content": [{"id": str(i), "name": f"Software Engineer {i}", "company": {"identifier": slug},
                         "releasedDate": (now - timedelta(days=days)).isoformat()}
                        for i in range(offset, min(total, offset + 100))],
        })

    with monkeypatch.context() as limited:
        limited.setattr(scanner, "SMART_MAX_PAGES", 1)
        partial = run(catalog, boards, Simulation(), handler)
        assert partial["boards_partial"] == partial["boards_complete"] == 1
        assert partial["by_ats"]["smartrecruiters"]["partial_errors"] == 0
    assert calls == [("Partial", 0), ("Complete", 0)]
    snap = seo.rebuild_seo_snapshot()
    assert snap.companies["partial"].truncated and snap.companies["partial"].total_open == 101
    assert [c.name for c in snap.freshest] == [c.name for c in snap.longest_sitting] == ["Complete"]
    platform = next(p for p in snap.report.platforms if p.ats_type == "smartrecruiters")
    assert (platform.board_count, platform.total_roles, platform.median_days_open, platform.fresh_pct) == (1, 12, 35, 0)
    assert "/companies/partial" not in seo._study(snap)
    calls.clear()
    run(catalog, boards, Simulation(), handler)
    assert calls == [("Partial", 0), ("Partial", 100), ("Complete", 0)]
    snap = seo.get_seo_snapshot()
    assert not snap.companies["partial"].truncated and snap.freshest[0].name == "Partial"
    with closing(get_conn()) as conn:
        assert conn.execute("SELECT status FROM jobs WHERE url=?", (retained["url"],)).fetchone()[0] == "CLOSED"
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE status='NEW' AND company_name='Partial'").fetchone()[0] == 101


def test_smartrecruiters_invalid_second_page_keeps_prior_snapshot(catalog):
    source = {"name": "Sample", "ats_type": "smartrecruiters", "slug": "Sample",
              "url": "https://api.smartrecruiters.com/v1/companies/Sample/postings"}
    live.initialize_public_index([source])
    live._persist_batch_results([(source, [{"title": "Software Engineer", "url": "https://jobs.example.test/old"}], True)])

    def repeated_page(request):
        return httpx.Response(200, json={"totalFound": 200, "content": [
            {"id": str(i), "name": f"Software Engineer {i}"} for i in range(100)]})

    result = run(catalog, [source], Simulation(), repeated_page)
    assert result["boards_err"] == 1 and not result["new_jobs"]
    with closing(get_conn()) as conn:
        assert [r[0] for r in conn.execute("SELECT url FROM jobs WHERE status='NEW'")] == ["https://jobs.example.test/old"]


@pytest.mark.parametrize("total,complete", [(20, True), (120, False)])
def test_workday_page_limit_preserves_sample_without_claiming_completeness(monkeypatch, total, complete):
    offsets = []

    async def page(client, method, url, *, json, timeout):
        offset = json["offset"]
        offsets.append(offset)
        payload = {"jobPostings": [{"title": "Software Engineer", "externalPath": f"/job/{i}"}
                                   for i in range(offset, offset + 20)]}
        if not offset:
            payload["total"] = total
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(scanner, "pinned_request", page)
    cfg = {"type": "workday", "url": "https://sample.wd1.myworkdayjobs.com/wday/cxs/sample/careers/jobs"}

    async def fetch():
        async with httpx.AsyncClient(trust_env=False) as client:
            return await scanner.fetch_feed(client, {}, asyncio.Semaphore(1), {"name": "Sample"}, cfg, Simulation().policy)

    _, _, jobs, ok = asyncio.run(fetch())
    assert ok is complete and len(jobs) == min(100, total)
    assert offsets == list(range(0, len(jobs), 20))


def test_scanner_preserves_roles_when_one_of_several_feeds_raises(catalog, monkeypatch):
    boards = [board("partial"), board("complete")]
    live.initialize_public_index(boards)
    live._persist_batch_results([(b, [{"title": "Backend Engineer", "url": "https://example.test/job"}], True) for b in boards])
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE jobs SET last_seen_at='2020-01-01'")
        conn.execute("UPDATE companies SET ats_configs_json=? WHERE name='partial'",
                     (json.dumps([{"url": "https://example.test/ok"}, {"url": "https://example.test/error"}]),))

    async def fetch(client, hosts, sem, company, cfg, policy):
        if cfg["url"].endswith("/error"):
            raise RuntimeError("one broken adapter")
        return company["name"], cfg, [], True

    monkeypatch.setattr(scanner, "fetch_feed", fetch)
    summary = asyncio.run(scanner.run_full_scan())
    assert summary["feeds_ok"] == 2 and summary["feeds_err"] == 1 and summary["closed_expired"] == 1
    with closing(get_conn()) as conn:
        assert dict(conn.execute("SELECT company_name,status FROM jobs")) == {"partial": "NEW", "complete": "CLOSED"}
