"""A check timestamp is not a window identifier."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from xml.etree import ElementTree as ET

import httpx
from fastapi.testclient import TestClient

from jobos import history, live_index as live, seo, workday_cxs as wd
from jobos.crawl import CrawlPolicy
from jobos.db import get_conn
from jobos.saas import alerts
from jobos.server import app
from storage_fixtures import empty_db as empty_db, live_env as live_env

BOARD = dict(name="Window Fixture", slug="window-fixture", ats_type="workday",
             url="https://window.test/feed", career_url="https://window.test/careers")


def test_tied_windows_replace_membership_without_rewriting_evidence(empty_db, live_env, tmp_path, monkeypatch):
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)
    stamp = history._stamp(now)
    roles = [dict(title=f"Software Engineer Intern {key}", location="Pune", external_job_id=key,
                  url=f"https://window.test/careers/job/Pune/Intern_{key}",
                  first_published_at=history._stamp(now - timedelta(days=i)))
             for i, key in enumerate("DCBA")]
    all_urls = {j["url"] for j in roles}
    monkeypatch.setattr(live, "load_public_catalog", lambda: [BOARD])
    monkeypatch.setattr(live, "utc_now", lambda: stamp)
    monkeypatch.setenv("GHOSTLESS_HISTORY_DATABASE_URL", empty_db._url)

    def write(rows, partial=True):
        batch = [({**BOARD, "truncated": partial}, rows, True)]
        live._persist_batch_results(batch)
        history.sync_board_batch_to_history(history.get_history_db(), batch, now=now)
        seo.rebuild_seo_snapshot()

    def check(rows, ambiguous=False):
        current = {j["url"] for j in rows}
        items = client.get("/api/jobs?sort=freshest").json()["items"]
        assert {item["url"] for item in items} == all_urls
        assert all(item["last_seen_at"] == item["source_last_checked_at"] == stamp for item in items)
        assert all(item["source_truncated"] and not item["source_fail_streak"] for item in items)
        if current:
            grouped = client.get("/api/jobs?sort=freshest&one_per_company=true").json()["items"]
            assert grouped[0]["url"] in current
        assert all(bool(item["source_window_unknown"]) == ambiguous for item in items)
        company = {j["url"]: j for j in client.get("/api/companies/window-fixture").json()["jobs"]}
        assert set(company) == all_urls
        assert all((company[i["url"]]["source_retained"], company[i["url"]]["source_window_unknown"])
                   == (int(i["source_retained"]), int(i["source_window_unknown"])) for i in items)
        assert {item["url"] for item in items if not item["source_retained"]} == current
        radar = seo.get_seo_snapshot().internships
        assert (radar.total_open, radar.observed_recent) == (4, len(current))
        page = client.get("/internships").text
        assert page.count("Availability unconfirmed") == 4 - len(current)
        if ambiguous:
            assert "Not seen in the latest partial check" not in page and "EARLIER LISTING" not in page
            assert page.count("Unable to confirm this listing") == 4
            assert "0 confirmed in the latest check, 4 unconfirmed" in page
        elif 0 < len(current) < len(all_urls):
            assert page.count("Not seen in the latest partial check") == 4 - len(current)
        recent = ET.fromstring(client.get("/api/feed.xml?segment=internships&freshness=7d").content)
        assert {i.text for i in recent.findall("./channel/item/link")} == current
        feed = ET.fromstring(client.get("/api/feed.xml?segment=internships&freshness=all").content)
        rss = {r.findtext("link"): r.findtext("category") for r in feed.findall("./channel/item")}
        assert set(rss) == all_urls
        assert {url for url, label in rss.items() if label == "UNCONFIRMED"} == all_urls - current
        if ambiguous:
            assert all("Latest observation unconfirmed." in item.findtext("description")
                       for item in feed.findall("./channel/item"))
        assert not alerts._fresh_jobs()

    with TestClient(app) as client:
        write(roles, partial=False)
        assert roles[0]["url"] in {j["url"] for j in alerts._fresh_jobs()}
    for i, window in enumerate((roles[1:], roles[:2], [], roles[1:])):
        with TestClient(app) as client:
            write(window)
            check(window)
        monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / f"restart-{i}.db"))
        with TestClient(app) as client:
            # Four rows share the time but no shared v7 field identifies which subset was checked.
            check([], ambiguous=bool(window))
    now += timedelta(seconds=1)
    stamp = history._stamp(now)
    with TestClient(app) as client:
        write(roles[1:])
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "distinct.db"))
    with TestClient(app) as client:
        reloaded = client.get("/api/jobs").json()["items"]
        assert {j["url"] for j in reloaded if not j["source_retained"]} == all_urls - {roles[0]["url"]}
        assert not any(j["source_window_unknown"] for j in reloaded)
        write(roles[:1], partial=False)
        assert {j["url"] for j in alerts._fresh_jobs()} == {roles[0]["url"]}
        with closing(get_conn()) as conn:
            assert conn.execute("SELECT COUNT(*) FROM jobs WHERE status='CLOSED'").fetchone()[0] == 3


def test_exhausted_prefix_keeps_evidence_but_not_false_membership_on_restore(empty_db, live_env, tmp_path, monkeypatch):
    board = {**BOARD, "url": "https://window-fixture.wd1.myworkdayjobs.com/wday/cxs/window-fixture/Site/jobs",
             "india_applied_facets": {"locationCountry": [wd.WORKDAY_INDIA_COUNTRY_ID]}}
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    first = stamp = history._stamp(now)
    monkeypatch.setattr(live, "load_public_catalog", lambda *_: [board])
    monkeypatch.setattr(live, "utc_now", lambda: stamp)
    monkeypatch.setattr(wd, "public_address", AsyncMock(return_value="192.0.2.1"))
    monkeypatch.setenv("GHOSTLESS_HISTORY_DATABASE_URL", empty_db._url)

    def scan(keys, fault=""):
        async def page(ep, address, body):
            if body["appliedFacets"] and fault == "timeout":
                raise httpx.ReadTimeout("fixture")
            status = 429 if body["appliedFacets"] and fault == "limited" else 200
            posts = [dict(title=f"Software Engineer Intern {k}", locationsText="Pune", postedOn=now.date().isoformat(),
                          externalPath=f"/job/Pune/Intern_{k}") for k in keys]
            if fault and posts:
                posts[0]["title"] += " Revised"
            return httpx.Response(status, json={"total": len(posts), "jobPostings": posts}, request=httpx.Request("POST", ep.url))

        monkeypatch.setattr(wd, "_post", page)
        result = asyncio.run(live.refresh_live_index(policy=CrawlPolicy(sleep=AsyncMock())))
        assert (result["boards_ok"], result["boards_err"]) == ((0, 1) if fault else (1, 0))

    def check(client, seen, *, ambiguous=False):
        items = client.get("/api/jobs").json()["items"]
        assert len(items) == 4 and not alerts._fresh_jobs()
        assert {j["url"][-1] for j in items if not j["source_retained"]} == set(seen)
        recent = client.get("/api/jobs?freshness=fresh_72h").json()
        assert recent["total"] == len(seen) and {j["url"][-1] for j in recent["items"]} == set(seen)
        assert all(bool(j["source_window_unknown"]) == ambiguous for j in items)
        assert [j["url"][-1] for j in items if "Revised" in j["title"]] == ["A"]
        with history.get_history_db().read_tx() as tx:
            row = tx.one("SELECT last_ok_at, health_ok FROM board_crawl_state")
            assert row == {"last_ok_at": first, "health_ok": 0}
            assert not tx.one("SELECT 1 FROM job_observations WHERE disappeared_at IS NOT NULL")

    with TestClient(app) as client:
        scan("ABCD")
        assert len(alerts._fresh_jobs()) == 4
        scan("ABC", "timeout")
        check(client, "ABC")
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "tied.db"))
    with TestClient(app) as client:
        check(client, "", ambiguous=True)
        stamp = history._stamp(now + timedelta(seconds=1))
        scan("ABC", "timeout")
        check(client, "ABC")
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "distinct.db"))
    with TestClient(app) as client:
        check(client, "ABC")
        scan("D", "limited")
        check(client, "")
        scan("D")
        assert [job["title"] for job in alerts._fresh_jobs()] == ["Software Engineer Intern D"]
        assert client.get("/api/jobs").json()["total"] == 1


def test_complete_heartbeat_at_tied_partial_does_not_expire_or_promote_omission(empty_db, live_env, tmp_path, monkeypatch):
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)
    empty_db.migrate()
    live.initialize_public_index([BOARD])
    roles = [dict(title=f"Software Engineer Intern {key}", url=BOARD["career_url"] + "/job/Pune/" + key,
                  external_job_id=key, posted_at="Posted Today", first_published_at="", age_days_fallback=0)
             for key in ("A", "B")]
    for hours, partial in ((73, False), (72, False), (72, True)):
        moment = now - timedelta(hours=hours)
        monkeypatch.setattr(live, "utc_now", lambda moment=moment: history._stamp(moment))
        batch = [({**BOARD, "truncated": partial}, roles[:1] if partial else roles, True)]
        live._persist_batch_results(batch)
        history.sync_board_batch_to_history(empty_db, batch, now=moment)
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "restored.db"))
    live.initialize_public_index([BOARD])
    assert history.hydrate_sqlite_from_history(empty_db, now=now) == 72 * 3600
    with closing(get_conn()) as conn:
        rows = conn.execute("SELECT external_job_id,window_seen,last_seen_at FROM jobs ORDER BY external_job_id").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("A", 1), ("B", 0)]
    assert all(r[2] == history._stamp(moment) for r in rows)
