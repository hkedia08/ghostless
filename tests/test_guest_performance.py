"""Guest index reads, exercised with synthetic SQLite data and in-process HTTP."""

import csv
import io
import zlib
from collections import Counter
from concurrent.futures import Future
from contextlib import closing
from threading import Event, Lock, Thread
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from jobos import db, scanner, seo, server
from jobos.saas.routes import Runtime

SUMMARY = "/api/stats/live?summary=true"
DIRECTORY = "/api/companies?has_jobs=true&page_size=500"
PICKER = DIRECTORY + "&picker=true"


@pytest.fixture
def guest(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "index.db"))
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DEMO", "0")
    monkeypatch.setenv("SAAS_ENABLED", "0")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://ghostless.test")
    monkeypatch.setattr(db, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(server.saas, "RUNTIME", Runtime())
    monkeypatch.setitem(server.LIVE_INDEX_STATE, "running", False)
    monkeypatch.setattr(seo, "_SNAPSHOT", None)
    db.init_db()
    with closing(db.get_conn()) as conn, conn:
        conn.executemany(
            "INSERT INTO companies(name,norm_name,tier,ats_type,career_url,jobs_found) VALUES (?,lower(?),'Tech',?,?,99)",
            [(name, name, ats, url) for name, ats, url in (
                ("Acme", "greenhouse", "https://acme.test/careers"),
                ("Beta", "lever", "mailto:beta@example.test"),
                ("Other", "portal_only", ""),
            )],
        )
        conn.executemany(
            "INSERT INTO jobs(job_hash,company_name,tier,title,url,status,first_seen_at,last_seen_at,date_known,freshness_tier)"
            " VALUES (?,?,'Tech','Software Engineer',?,?,'2025-01-01','2025-01-01',0,'UNKNOWN')",
            [("a", "Acme", "https://acme.test/job/1", "NEW"),
             ("b", "Beta", "https://beta.test/job/1", "NEW"),
             ("c", "Other", "https://other.test/job/1", "CLOSED"),
             ("d", "Other", "https://example.com/demo-jobs/1", "NEW")],
        )
    seo.rebuild_seo_snapshot()
    with closing(TestClient(server.app)) as client:
        yield client


@pytest.mark.parametrize("grouped, expected", [(False, ["b", "a2", "a"]), (True, ["b", "a2"])])
def test_uncached_search_counts_and_pages_the_same_matches(guest, monkeypatch, grouped, expected):
    stamp = "2025-01-01T00:00:00Z"
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE companies SET ats_type='workday', truncated=1, health_ok=0, last_checked_at=? WHERE name='Acme'",
                     (stamp,))
        conn.execute("UPDATE jobs SET title='SWE ' || job_hash, department='Z\u00fcrich C++ %_', last_seen_at=?,"
                     " fit_score=CASE WHEN job_hash='a' THEN 99 ELSE 90 END, window_seen=0", (stamp,))
        conn.execute("INSERT INTO jobs(job_hash,company_name,tier,title,department,url,first_seen_at,last_seen_at,"
                     " fit_score,window_seen) VALUES ('a2','Acme','Tech','Software Engineer II',"
                     " 'Z\u00fcrich C++ %_','https://acme.test/job/2',?,?,80,1)", (stamp, stamp))
    seo.rebuild_seo_snapshot()
    calls = Counter()
    match = scanner.search_match

    def counted(term, title, *fields):
        calls[term, title] += 1
        return match(term, title, *fields)

    monkeypatch.setattr(scanner, "search_match", counted)
    filters = {"q": "(SWE), Z\u00dcRICH C++ %_", "one_per_company": grouped, "min_score": 70, "sort": "freshest"}
    first = guest.get("/api/jobs", params=filters).json()
    assert first["total"] == len(expected)
    assert [item["job_hash"] for item in first["items"]] == expected
    assert all("matched_total" not in item and ("rn" in item) == grouped for item in first["items"])
    assert [item["source_retained"] for item in first["items"]] == [int(key == "a") for key in expected]
    assert calls and max(calls.values()) == 1
    calls.clear()
    beyond = guest.get("/api/jobs", params={**filters, "page": 99}).json()
    assert beyond["total"] == len(expected) and not beyond["items"]
    assert calls and max(calls.values()) == 1
    calls.clear()
    export = guest.get("/api/export/csv", params={**filters, "limit": 1})
    assert export.headers["x-export-total"] == str(len(expected))
    assert export.headers["x-export-truncated"] == "true"
    assert [r["title"] for r in csv.DictReader(io.StringIO(export.text))] == [first["items"][0]["title"]]
    assert calls and max(calls.values()) == 1
    empty = guest.get("/api/jobs", params={**filters, "q": "C++ %__"}).json()
    assert empty["total"] == 0 and empty["items"] == []


def test_browse_export_keeps_total_and_rows_on_one_snapshot(guest, monkeypatch):
    def connection():
        conn = db.get_conn()
        reads = 0

        def publish_between_reads(sql):
            nonlocal reads
            if sql.lstrip().startswith("SELECT"):
                reads += 1
                if reads == 2:
                    with closing(db.get_conn()) as writer, writer:
                        writer.execute("UPDATE jobs SET inventory_visible=0 WHERE job_hash='b'")

        conn.set_trace_callback(publish_between_reads)
        return conn

    with monkeypatch.context() as scope:
        scope.setattr(server, "get_conn", connection)
        response = guest.get("/api/export/csv?min_score=0&sort=company")
    assert response.headers["x-export-total"] == "2"
    assert [row["company"] for row in csv.DictReader(io.StringIO(response.text))] == ["Acme", "Beta"]
    assert guest.get("/api/jobs").json()["total"] == 1


def test_guest_summary_skips_event_storage_but_keeps_current_index_counts(guest, monkeypatch):
    totals = Mock(return_value={"applies": 7})
    monkeypatch.setattr(server.saas.RUNTIME, "event_totals", totals)
    counts = Mock(wraps=server._query_metrics)
    monkeypatch.setattr(server, "_query_metrics", counts)
    response = guest.get(SUMMARY)
    totals.assert_not_called()
    assert response.headers["cache-control"] == "private, no-store"
    summary = response.json()
    assert summary["active_jobs"] == summary["companies_indexed"] == 2
    assert summary["example_jobs"] == 0 and "events" not in summary
    monkeypatch.setitem(server.LIVE_INDEX_STATE, "running", True)
    assert guest.get(SUMMARY).json()["indexing"]["running"] is True
    counts.assert_called_once()
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE jobs SET status='CLOSED' WHERE job_hash='a'")
    assert guest.get(SUMMARY).json()["active_jobs"] == 1
    seo.rebuild_seo_snapshot()
    assert guest.get(SUMMARY).json()["active_jobs"] == 1
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "0")
    assert guest.get(SUMMARY).json()["api_companies"] == 2
    totals.assert_not_called()


def test_default_stats_keep_guest_counters_private_and_separate_from_publications(guest):
    with closing(db.get_conn()) as conn, conn:
        conn.executemany("INSERT INTO event_counters VALUES (?, ?, '2025-01-01')",
                         [("inventory_publications", 3), ("applies", 7)])
    for path in ("/api/stats/live", "/api/stats"):
        response = guest.get(path)
        events = response.json()["events"]
        assert events["applies"] == 7 and "inventory_publications" not in events
        assert response.headers["cache-control"] == "private, no-store"
        assert "etag" not in response.headers


def test_picker_projects_visible_directory_and_retains_cache_boundaries(guest, monkeypatch):
    directory = guest.get(DIRECTORY)
    picker = guest.get(PICKER)
    assert len(picker.content) < len(directory.content)
    assert picker.json()["items"] == [
        {"name": "Acme", "jobs_found": 1, "career_url": "https://acme.test/careers"},
        {"name": "Beta", "jobs_found": 1, "career_url": ""},
    ]
    assert "ats_type" in directory.json()["items"][0]
    assert guest.get(PICKER + "&page=2").json()["total"] == 2
    assert guest.get(PICKER + "&q=beta").json()["total"] == 1
    tags = {"If-None-Match": picker.headers["etag"]}
    assert guest.get(PICKER, headers=tags).status_code == 304
    for header in ({"Cookie": "visitor=fixture"}, {"Authorization": "Bearer fixture"}):
        private = guest.get(PICKER, headers={**tags, **header})
        assert private.status_code == 200 and "etag" not in private.headers
        assert private.headers["cache-control"] == "private, no-store"
    monkeypatch.setitem(server.LIVE_INDEX_STATE, "running", True)
    warming = guest.get(PICKER, headers=tags)
    assert warming.status_code == 200 and warming.headers["cache-control"] == "private, no-store"
    monkeypatch.setitem(server.LIVE_INDEX_STATE, "running", False)
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE jobs SET status='CLOSED' WHERE job_hash='b'")
    changed = guest.get(PICKER, headers=tags)
    assert changed.status_code == 200 and changed.json()["total"] == 1
    assert changed.headers["cache-control"] == "private, no-store" and "etag" not in changed.headers


def test_guest_jobs_coalesce_only_identical_concurrent_cache_misses(guest, monkeypatch):
    where_sql, params = server._build_jobs_where()
    pages_by_stripe = {}
    for page in range(1, 34):
        query = (where_sql, tuple(params), "score", True, page, 50)
        stripe = hash(query) % 32
        if stripe in pages_by_stripe:
            first_page, other_page = pages_by_stripe[stripe], page
            break
        pages_by_stripe[stripe] = page
    else:
        pytest.fail("33 distinct queries must collide on 32 stripes")

    computing, waiting, release = Event(), Event(), Event()
    calls = Counter()

    class ObservedLock:
        def __init__(self):
            self.lock = Lock()

        def __enter__(self):
            if self.lock.locked():
                waiting.set()
            assert self.lock.acquire(timeout=5), "job cache lock was not released"

        def __exit__(self, *_exc):
            self.lock.release()

    def compute(_where, _params, _sort, _grouped, page, _page_size):
        with calls_lock:
            calls[page] += 1
        if page == first_page:
            computing.set()
            release.wait()
        return str(page).encode(), 1

    calls_lock = Lock()
    monkeypatch.setattr(server, "threading", SimpleNamespace(Lock=ObservedLock))
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: 60))
    monkeypatch.setattr(server, "_jobs_body", compute)

    workers = []

    def start(page):
        result = Future()

        def read():
            try:
                request = Request({"type": "http", "method": "GET", "path": "/api/jobs", "headers": []})
                request.state.cacheable_index = True
                response = server.api_jobs(request, one_per_company=True, page=page, page_size=50)
                result.set_result(response.body)
            except Exception as exc:
                result.set_exception(exc)

        worker = Thread(target=read, daemon=True)
        worker.start()
        workers.append(worker)
        return result

    try:
        first = start(first_page)
        assert computing.wait(timeout=5), "first request did not reach its cache miss"
        other = start(other_page)
        assert other.result(timeout=5) == str(other_page).encode()
        assert not first.done()
        identical = start(first_page)
        assert waiting.wait(timeout=5), "identical request did not wait on the held cache lock"
        assert not identical.done()
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=5)
        assert not any(worker.is_alive() for worker in workers)

    assert first.result() == identical.result() == str(first_page).encode()
    assert calls == {first_page: 1, other_page: 1}


def test_guest_jobs_cache_miss_error_releases_key(guest, monkeypatch):
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: 60))
    compute = Mock(side_effect=[ValueError("controlled miss"), (b"{}", 0)])
    monkeypatch.setattr(server, "_jobs_body", compute)

    with pytest.raises(ValueError, match="controlled miss"):
        guest.get("/api/jobs")

    assert not server._JOB_LOCKS
    assert guest.get("/api/jobs").json() == {}
    assert guest.get("/api/jobs").json() == {}
    assert compute.call_count == 2


def test_guest_jobs_cache_compression_is_opt_in_and_preserves_responses(guest, monkeypatch):
    monkeypatch.delenv("JOBOS_COMPRESS_JOBS_CACHE", raising=False)
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: 60))
    cache = server._cached_jobs
    entries = []

    def capture(*key):
        entries.append(cache(*key))
        return entries[-1]

    monkeypatch.setattr(server, "_cached_jobs", capture)
    original = guest.get("/api/jobs")
    assert original.status_code == 200 and entries == [(original.content, 2)]
    monkeypatch.setenv("JOBOS_COMPRESS_JOBS_CACHE", "1")
    first = guest.get("/api/jobs")
    stored, total = entries[-1]
    assert total == 2 and len(stored) < len(original.content)
    assert zlib.decompress(stored) == first.content == original.content
    assert first.headers["etag"] == original.headers["etag"] and "content-encoding" not in first.headers
    tags = {"If-None-Match": original.headers["etag"]}
    hits = cache.cache_info().hits
    assert guest.get("/api/jobs", headers=tags).status_code == 304
    assert cache.cache_info().hits == hits + 1

    reads = len(entries)
    for header in ({"Cookie": "visitor=fixture"}, {"Authorization": "Bearer fixture"}):
        private = guest.get("/api/jobs", headers={**tags, **header})
        assert private.status_code == 200 and private.content == original.content
        assert private.headers["cache-control"] == "private, no-store" and "etag" not in private.headers
    monkeypatch.setitem(server.LIVE_INDEX_STATE, "running", True)
    assert guest.get("/api/jobs").content == original.content
    monkeypatch.setitem(server.LIVE_INDEX_STATE, "running", False)
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE jobs SET title='Revised' WHERE job_hash='b'")
    dirty = guest.get("/api/jobs", headers=tags)
    assert dirty.status_code == 200 and b"Revised" in dirty.content and len(entries) == reads
    seo.rebuild_seo_snapshot()
    published = guest.get("/api/jobs", headers=tags)
    assert published.status_code == 200 and published.content == dirty.content
    assert published.headers["etag"] != original.headers["etag"] and len(entries) == reads + 1


def test_guest_boot_and_warmup_pause_coalesce_and_refresh_equal_counts(guest, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    monkeypatch.setitem(server.LIVE_INDEX_STATE, "running", True)
    monkeypatch.setitem(server.LIVE_INDEX_STATE, "boards_done", 0)
    monkeypatch.setitem(server.LIVE_INDEX_STATE, "boards_total", 2)
    requests = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "ghostless.test" or route.request.method != "GET":
            return route.abort()
        if url.path.startswith("/api/"):
            requests.append(url.path if url.path == "/api/jobs" or not url.query else url.path + "?" + url.query)
        if url.path == "/api/account":
            return route.fulfill(json={"enabled": False, "authenticated": False})
        response = guest.get(url.path + ("?" + url.query if url.query else ""))
        route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.context.route("**/*", serve)
        page.clock.install()
        page.goto("https://ghostless.test/", wait_until="networkidle")
        assert sorted(requests) == ["/api/account", PICKER, "/api/jobs", SUMMARY]
        page.clock.run_for(3500)
        assert len(requests) == 4
        monkeypatch.setitem(server.LIVE_INDEX_STATE, "boards_done", 1)
        page.clock.run_for(11500)
        playwright.expect(page.locator("#liveNote")).to_contain_text("1/2")
        assert requests[4:] == [SUMMARY]
        visibility = """hidden => {
            Object.defineProperty(document, 'hidden', {value: hidden, configurable: true});
            document.dispatchEvent(new Event('visibilitychange'));
        }"""
        page.evaluate(visibility, True)
        page.clock.fast_forward(60000)
        assert requests[4:] == [SUMMARY]
        pending = []
        page.route("**/api/stats**", lambda route: pending.append(route))
        with page.expect_request("**/api/stats/live**"):
            page.evaluate(visibility, False)
        page.clock.fast_forward(60000)
        assert len(pending) == 1
        with closing(db.get_conn()) as conn, conn:
            conn.execute("UPDATE jobs SET title='Updated opening' WHERE job_hash='b'")
        monkeypatch.setitem(server.LIVE_INDEX_STATE, "running", False)
        with page.expect_response("**/api/jobs?**"):
            pending[0].fallback()
        playwright.expect(page.locator("#main")).to_contain_text("Updated opening")
        page.clock.fast_forward(60000)
        assert len(pending) == 1
        browser.close()
