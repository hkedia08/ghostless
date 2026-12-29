"""Live Public Index engine: SSRF-safe ATS crawler, catalog initialization, and Ghost Index queries."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import statistics
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, UTC, timedelta
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from . import workday_cxs
from .bootstrap import norm_name
from .crawl import CHALLENGE_COOLDOWN, CrawlPolicy, Oversized, Provider
from .db import ROOT_DIR, get_conn, init_db, utc_now, visible_jobs_sql
from .ghost_xray import (
    ALLOWED_ATS_HOSTS,
    GHOST_AGE_THRESHOLD_DAYS,
    _safe_http_url,
    compute_company_grade,
    compute_ghost_xray,
    parse_iso_datetime,
    validate_ats_url,
)
from .http_policy import career_host
from .scanner import (
    classify_region,
    make_job_hash,
    normalize_location,
    parse_jobs_from_response,
    score_public_job,
    smartrecruiters_window,
)

if TYPE_CHECKING:
    from .inventory import Owner

PUBLIC_INDEX_PATH = ROOT_DIR / "feeds" / "public_index.json"
if not PUBLIC_INDEX_PATH.exists():
    # Installed wheel: the catalog ships inside the package (see pyproject package-dir).
    PUBLIC_INDEX_PATH = Path(__file__).resolve().parent / "_catalog" / "public_index.json"
DEFAULT_REFRESH_INTERVAL_HOURS = 6.0
DEFAULT_CONCURRENCY = 10
PUBLIC_PROVIDERS = ("greenhouse", "ashby", "lever", "smartrecruiters", "workday")
# A bounded check marks the board unhealthy but still confirms the rows it actually saw.
# Failure preserves the preceding truncation flag. Neither case authorizes closing unseen jobs.
RETAINED_SQL = """CASE WHEN c.fail_streak IS NOT 0 THEN 1
    WHEN c.truncated = 1 THEN CASE WHEN c.check_status IN ('','partial','partial_error')
        AND j.last_seen_at = c.last_checked_at
        AND (c.ats_type NOT IN ('workday','smartrecruiters') OR j.window_seen = 1)
        AND julianday(j.last_seen_at) <= julianday('now') THEN 0 ELSE 1 END
    WHEN c.health_ok = 1 AND c.check_status IN ('','complete')
        AND (c.last_checked_at IS NULL OR j.last_seen_at = c.last_checked_at) THEN 0
    ELSE 1 END"""
# A healthy flag on its own is not proof of an observation (e.g. a new catalog entry).
# Window membership is required in addition to the timestamp, even when two checks tie.
OBSERVED_SQL = f"({RETAINED_SQL} = 0 AND valid_check(c.last_checked_at))"
FRESH_TIER_SQL = f"j.date_known=1 AND j.freshness_tier='FRESH' AND j.days_open BETWEEN 0 AND 3 AND {OBSERVED_SQL}"
RECENT_AGE_SQL = "j.date_known=1 AND j.freshness_tier IN ('FRESH','ACTIVE') AND j.days_open BETWEEN 0 AND 7 AND j.age_floor_since=''"
FRESH_WEEK_SQL = f"{RECENT_AGE_SQL} AND {OBSERVED_SQL}"
UNCONFIRMED_RECENT_SQL = f"({RECENT_AGE_SQL} AND NOT {OBSERVED_SQL})"
WINDOW_UNKNOWN_SQL = """c.ats_type IN ('workday','smartrecruiters') AND c.truncated=1 AND c.fail_streak=0 AND c.jobs_found>0
    AND c.check_status IN ('','partial','partial_error')
    AND j.window_seen IS NULL AND j.last_seen_at=c.last_checked_at"""
MAX_BOARD_BYTES = 15 * 1024 * 1024
logger = logging.getLogger(__name__)

LIVE_INDEX_STATE: dict[str, Any] = {
    "running": False,
    "boards_total": 0,
    "boards_done": 0,
    "boards_ok": 0,
    "boards_err": 0,
    "boards_skipped": 0,
    "boards_partial": 0,
    "boards_link_only": 0,
    "live_jobs_indexed": 0,
    "last_started_at": None,
    "last_finished_at": None,
    "last_duration_sec": None,
    "last_error": None,
    "by_ats": {name: Provider().report() for name in PUBLIC_PROVIDERS},
    "inventory": {"revision": 0, "last_successful_check_at": None, "synchronized": False},
}

def load_public_catalog(catalog_path: Path | None = None) -> list[dict[str, Any]]:
    """Load and SSRF-validate all boards from feeds/public_index.json."""
    path = catalog_path or PUBLIC_INDEX_PATH
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    boards = raw.get("boards") or []
    validated: list[dict[str, Any]] = []
    for b in boards:
        url = str(b.get("url") or "").strip()
        if b.get("link_only") is True:
            # The original identity keeps prior observations addressable. Never turn a
            # careers link into an API endpoint, even when the employer changes ATS.
            if (not url and b.get("ats_type") in PUBLIC_PROVIDERS and b.get("slug") and b.get("name")
                    and career_host(_safe_http_url(b.get("career_url")))):
                validated.append(dict(b))
            continue
        try:
            clean_url = validate_ats_url(url)
            if b.get("ats_type") == "workday":
                ep = workday_cxs.parse_workday_cxs_url(clean_url)
                if ep.host not in raw.get("allowed_hosts", ()) or ep.tenant != b.get("slug"):
                    continue
            elif urlsplit(clean_url).hostname not in ALLOWED_ATS_HOSTS:
                continue
        except ValueError:
            continue
        item = dict(b)
        item["url"] = clean_url
        validated.append(item)
    return validated


@lru_cache(maxsize=1)
def public_ats_hosts() -> tuple[str, ...]:
    return tuple(sorted({urlsplit(b["url"]).hostname for b in load_public_catalog() if not b.get("link_only")}))


def ensure_catalog_companies(boards: list[dict[str, Any]], *, connection: sqlite3.Connection | None = None) -> int:
    """Upsert catalog companies into SQLite so directory & stats are populated immediately."""
    from .seo import canonical_slug

    if connection is None:
        init_db()
    conn = connection or get_conn()
    now = utc_now()
    try:
        for b in boards:
            name = str(b["name"]).strip()
            slug = canonical_slug(name)
            raw_slug = str(b.get("slug") or "")
            ats_type = str(b["ats_type"]).strip().lower()
            link_only = bool(b.get("link_only"))
            cfg = [] if link_only else [{"type": ats_type, "slug": raw_slug, "url": b["url"], "region": "Global"}]
            conn.execute(
                """
                INSERT INTO companies (
                    name, norm_name, tier, domain, comp_band, market, career_url,
                    ats_type, ats_configs_json, regions, tracker_status, health_ok, updated_at, slug, ats_slug, check_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Not Applied', ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    slug=excluded.slug, ats_slug=excluded.ats_slug,
                    health_ok=CASE WHEN excluded.check_status='link_only' THEN 0 ELSE companies.health_ok END,
                    check_status=CASE WHEN excluded.check_status='link_only' OR companies.check_status='link_only'
                                      THEN excluded.check_status ELSE companies.check_status END,
                    tier=excluded.tier,
                    domain=excluded.domain,
                    comp_band=excluded.comp_band,
                    market=excluded.market,
                    career_url=excluded.career_url,
                    ats_type=excluded.ats_type,
                    ats_configs_json=excluded.ats_configs_json,
                    regions=excluded.regions,
                    updated_at=excluded.updated_at
                """,
                (
                    name,
                    norm_name(name),
                    b.get("tier", "Tier 2 - Tech"),
                    b.get("domain", "Technology"),
                    b.get("comp_band", ""),
                    b.get("market", "Global"),
                    _safe_http_url(b.get("career_url")),
                    ats_type,
                    json.dumps(cfg),
                    b.get("regions", "Global"),
                    not link_only,
                    now,
                    slug,
                    raw_slug,
                    "link_only" if link_only else "",
                ),
            )
            if link_only:
                conn.execute("UPDATE jobs SET is_new_this_run=0 WHERE company_name=? AND is_new_this_run=1", (name,))
            if raw_slug and raw_slug != slug:
                conn.execute("INSERT INTO company_slug_aliases VALUES (?, ?, ?) ON CONFLICT(alias)"
                             " DO UPDATE SET company_slug=excluded.company_slug, source=excluded.source",
                             (raw_slug, slug, ats_type))
        if connection is None:
            conn.commit()
    finally:
        if connection is None:
            conn.close()
    return len(boards)


def initialize_public_index(boards: list[dict[str, Any]] | None = None) -> None:
    """Register the catalog without inventing listings or removing existing records."""
    catalog = boards if boards is not None else load_public_catalog()
    ensure_catalog_companies(catalog)
    LIVE_INDEX_STATE["boards_total"] = len(catalog)


async def _fetch_single_board(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    board: dict[str, Any],
    policy: CrawlPolicy | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    ats_type = str(board["ats_type"]).lower()
    policy = policy or CrawlPolicy()
    if board.get("link_only"):
        policy.providers.setdefault(ats_type, Provider()).link_only += 1
        return board, [], False
    url = validate_ats_url(board["url"])
    if ats_type == "workday":
        return await workday_cxs.fetch_board(board, policy, sem)
    if urlsplit(url).hostname not in ALLOWED_ATS_HOSTS:
        raise ValueError("Mismatched ATS endpoint")
    cfg = {"type": ats_type, "slug": board.get("slug", ""), "url": url}
    truncated = False
    attempted = False

    async def attempt(index: int) -> list:
        nonlocal attempted, truncated
        attempted = True
        remaining = MAX_BOARD_BYTES

        async def read_page(page_url: str) -> str:
            nonlocal remaining
            async with client.stream("GET", page_url, timeout=10.0 if not index else 30.0,
                                     follow_redirects=False, headers={"Accept-Encoding": "identity"}) as resp:
                if resp.status_code != 200:
                    raise httpx.HTTPStatusError("Board unavailable", request=resp.request, response=resp)
                if int(resp.headers.get("content-length", "0")) > remaining:
                    raise Oversized
                body = bytearray()
                async for chunk in resp.aiter_bytes(chunk_size=64 * 1024):
                    if len(body) + len(chunk) > remaining or resp.num_bytes_downloaded > remaining:
                        raise Oversized
                    body.extend(chunk)
                remaining -= max(len(body), resp.num_bytes_downloaded)
            return body.decode("utf-8-sig")

        if ats_type == "smartrecruiters":
            jobs, truncated = await smartrecruiters_window(url, cfg, read_page)
            return jobs
        return parse_jobs_from_response(ats_type, cfg, await read_page(url), 200, strict=True)

    async with sem:
        jobs = await policy.fetch(ats_type, board["name"], attempt, partial=lambda: truncated)
        if not attempted:
            board = {**board, "_skipped": True, "_cooldown_until": policy.cooldown_until(ats_type)}
        elif truncated:
            board = {**board, "truncated": True}
        return board, jobs or [], jobs is not None


def _outcome(board: dict, jobs: list, ok: bool) -> str:
    if board.get("link_only"):
        return "link_only"
    if board.get("_skipped"):
        return "skipped"
    if not ok:
        return "partial_error" if workday_cxs.verified_prefix(board, jobs) else "failed"
    return "partial" if board.get("truncated") else "complete"


def _counts(outcomes: Counter) -> dict:
    return {
        "boards_ok": outcomes["complete"] + outcomes["partial"],
        "boards_err": outcomes["failed"] + outcomes["partial_error"],
        "boards_complete": outcomes["complete"], "boards_failed": outcomes["failed"],
        "boards_partial": outcomes["partial"] + outcomes["partial_error"],
        "boards_partial_errors": outcomes["partial_error"],
        "boards_skipped": outcomes["skipped"], "boards_link_only": outcomes["link_only"],
    }


def adopt_coverage(version: dict) -> None:
    """Readers know committed board outcomes, not request timing or retry counts."""
    totals = Counter()
    providers = {}
    for name, row in version["coverage"].items():
        outcomes = Counter(complete=row["complete"], failed=row["failed"], skipped=row["skipped"],
                           partial=row["partial"] - row["partial_errors"], partial_error=row["partial_errors"],
                           link_only=row["link_only"])
        counts = _counts(outcomes)
        totals.update(outcomes)
        providers[name] = {**row, "boards_ok": counts["boards_ok"], "boards_err": counts["boards_err"],
                           "attempted": counts["boards_ok"] + counts["boards_err"]}
    LIVE_INDEX_STATE.update(scope="snapshot", last_error=None, boards_done=totals.total(), boards_total=totals.total(),
                            by_ats=providers, last_started_at=None, last_duration_sec=None,
                            last_finished_at=version["last_sweep_at"], **_counts(totals))


def _persist_batch_results(
    batch_results: list[tuple[dict[str, Any], list[dict[str, Any]], bool]],
    *, connection: sqlite3.Connection | None = None, checked_at: str | None = None,
) -> tuple[int, int, int, int]:
    """Write a batch of crawled ATS boards to SQLite with Ghost X-Ray tracking."""
    from .history import make_title_location_hash
    from .seo import canonical_slug

    now = checked_at or utc_now()
    ref_now = datetime.now(UTC)
    conn = connection or get_conn()
    cur = conn.cursor()
    ok_boards = 0
    err_boards = 0
    jobs_upserted = 0
    new_jobs = 0
    try:
        for board, raw_jobs, ok in batch_results:
            cname = str(board["name"]).strip()
            ats_type = str(board["ats_type"]).strip().lower()
            # A retained observation is still in inventory, not new in this run.
            cur.execute("UPDATE jobs SET is_new_this_run=0 WHERE company_name=? AND is_new_this_run=1", (cname,))
            status = _outcome(board, raw_jobs, ok)
            if status in ("link_only", "skipped"):
                cur.execute("UPDATE companies SET health_ok=0, check_status=? WHERE name=?", (status, cname))
                continue
            if ok:
                ok_boards += 1
            else:
                err_boards += 1
            if status == "failed":
                cur.execute(
                    "UPDATE companies SET health_ok=0, fail_streak=fail_streak+1, check_status='failed', "
                    "last_checked_at=? WHERE name=?",
                    (now, cname),
                )
                continue

            comp_matched = 0
            previous = {r["job_hash"]: r for r in cur.execute(
                "SELECT job_hash, status, external_job_id, posted_at, first_seen_at, last_seen_at, first_published_at, updated_at, repost_count, age_floor_since"
                " FROM jobs WHERE company_name = ? ORDER BY inventory_visible, status='NEW'", (cname,))}
            by_external = {r["external_job_id"]: r["job_hash"] for r in previous.values() if r["external_job_id"]}
            unseen = {key for key, row in previous.items() if row["status"] == "NEW"}
            processed = set()
            for j in raw_jobs:
                title = str(j.get("title") or "").strip()
                url = _safe_http_url(j.get("url"))
                if not title or not url:
                    continue
                loc = normalize_location(j.get("location"))
                posted = str(j.get("posted_at") or "").strip()
                first_pub = str(j.get("first_published_at", posted) or "").strip()
                upd_at = str(j.get("updated_at", first_pub) or "").strip()
                sal = str(j.get("salary_text") or "").strip()
                dept = str(j.get("department") or "").strip()
                snippet = str(j.get("description_snippet") or "").strip()

                age_fallback = j.get("age_days_fallback")
                jhash = make_job_hash(cname, title, url)
                external_id = str(j.get("external_job_id") or "").strip() or jhash
                if external_id in by_external:
                    jhash = by_external[external_id]
                elif (jhash in previous and previous[jhash]["external_job_id"]) or jhash in processed:
                    jhash = make_job_hash(cname, external_id, url)
                by_external[external_id] = jhash
                if jhash in processed:
                    continue
                processed.add(jhash)
                existing = previous.get(jhash)
                floor_since = ""
                if existing is not None:
                    orig_pub = existing["first_published_at"] or first_pub
                    observed_pub = parse_iso_datetime(first_pub)
                    if observed_pub and observed_pub < (parse_iso_datetime(orig_pub) or ref_now):
                        orig_pub = first_pub
                    first_pub = orig_pub
                if j.get("age_clamped") and not first_pub:
                    # Only an earlier 30+ label anchors the clamp, never an earlier first-sighting floor.
                    clamped_before = existing and workday_cxs.parse_workday_posted_on(existing["posted_at"]).age_clamped
                    floor_since = (existing["age_floor_since"] if clamped_before else "") or now
                xray = compute_ghost_xray(
                    first_pub, upd_at, floor_since or now,
                    prev_updated_at=existing["updated_at"] if existing else None,
                    prev_repost_count=(existing["repost_count"] or 0) if existing else 0,
                    age_days_fallback=age_fallback, age_clamped=bool(floor_since),
                    seen_since=existing["first_seen_at"] if existing else None, seen_until=now, now=ref_now,
                )
                if xray["seen_floor"] and not floor_since:
                    floor_since = existing["first_seen_at"]

                score, label, lane, wmode, reasons = score_public_job(
                    board,
                    title,
                    loc,
                    ats_type,
                    days_open=xray["days_open"],
                    freshness_tier=xray["freshness_tier"],
                    repost_count=xray["repost_count"],
                )
                if score < 0:
                    continue

                unseen.discard(jhash)
                region = classify_region(loc)
                comp_matched += 1
                jobs_upserted += 1
                identity = make_title_location_hash(canonical_slug(cname), title, loc)

                if existing is None:
                    new_jobs += 1
                    cur.execute(
                        """
                        INSERT INTO jobs (
                            job_hash, company_name, tier, ats_type, title, location, region, url,
                            posted_at, first_published_at, updated_at, first_seen_at, last_seen_at,
                            fit_score, fit_label, apply_lane, status, is_new_this_run,
                            age_days, days_open, date_known, repost_count, freshness_tier, ghost_reason,
                            work_mode, fit_reasons, salary_text, department, description_snippet, external_job_id, title_location_hash, age_floor_since
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            jhash,
                            cname,
                            board.get("tier", "Tier 2 - Tech"),
                            ats_type,
                            title,
                            loc,
                            region,
                            url,
                            posted or xray["first_published_at"][:10],
                            xray["first_published_at"],
                            xray["updated_at"],
                            now,
                            now,
                            score,
                            label,
                            lane,
                            xray["days_open"],
                            xray["days_open"],
                            xray["date_known"],
                            xray["repost_count"],
                            xray["freshness_tier"],
                            xray["ghost_reason"],
                            wmode,
                            reasons,
                            sal,
                            dept,
                            snippet,
                            external_id,
                            identity,
                            floor_since,
                        ),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE jobs
                        SET last_seen_at=?, location=?, region=?, posted_at=?,
                            first_published_at=?, updated_at=?, age_days=?, days_open=?, date_known=?,
                            repost_count=?, freshness_tier=?, ghost_reason=?,
                            fit_score=?, fit_label=?, apply_lane=?, work_mode=?,
                            fit_reasons=?, salary_text=?, department=?, description_snippet=?,
                            status='NEW', inventory_visible=1, is_new_this_run=0, title=?, url=?, external_job_id=?, title_location_hash=?, age_floor_since=?
                        WHERE job_hash=?
                        """,
                        (
                            now,
                            loc,
                            region,
                            posted or xray["first_published_at"][:10],
                            xray["first_published_at"],
                            xray["updated_at"],
                            xray["days_open"],
                            xray["days_open"],
                            xray["date_known"],
                            xray["repost_count"],
                            xray["freshness_tier"],
                            xray["ghost_reason"],
                            score,
                            label,
                            lane,
                            wmode,
                            reasons,
                            sal,
                            dept,
                            snippet,
                            title,
                            url,
                            external_id,
                            identity,
                            floor_since,
                            jhash,
                        ),
                    )

            truncated = bool(board.get("truncated"))
            cur.execute(
                "UPDATE companies SET health_ok=?, truncated=?, fail_streak=0, last_checked_at=?, jobs_found=?, "
                "check_status=? WHERE name=?",
                (not truncated, truncated, now, comp_matched, status, cname),
            )
            if truncated:
                if ats_type in ("workday", "smartrecruiters"):
                    # Timestamps are evidence of age, not unique check IDs.
                    cur.executemany("UPDATE jobs SET window_seen=1 WHERE job_hash=?", ((key,) for key in processed))
                    cur.executemany("UPDATE jobs SET window_seen=0 WHERE job_hash=?",
                                    ((key,) for key in unseen if previous[key]["last_seen_at"] == now))
                continue
            # Consecutive refreshes can share a second. Membership, not a timestamp tie, decides closure.
            cur.executemany(
                "UPDATE jobs SET status='CLOSED' WHERE job_hash=? AND status='NEW'",
                ((key,) for key in unseen),
            )

        if connection is None:
            conn.commit()
    finally:
        if connection is None:
            conn.close()
    return (ok_boards, err_boards, jobs_upserted, new_jobs)


def _order_workday_boards(boards: list[dict[str, Any]], priority_boards: frozenset[str]) -> None:
    # Keep each cluster's existing slots and batch budget. A cooldown skip isn't a new attempt.
    slots = defaultdict(list)
    for index, board in enumerate(boards):
        if board["ats_type"] == "workday" and not board.get("link_only"):
            cluster = workday_cxs.parse_workday_cxs_url(board["url"]).wd_cluster
            slots[cluster].append(index)
    if not slots:
        return
    with closing(get_conn()) as conn:
        checked = dict(conn.execute("SELECT name, last_checked_at FROM companies WHERE ats_type='workday'"))
    for positions in slots.values():
        queue = sorted((boards[i] for i in positions),
                       key=lambda b: (b["name"] not in priority_boards, checked.get(b["name"]) or ""))
        for index, board in zip(positions, queue, strict=True):
            boards[index] = board


async def refresh_live_index(
    *,
    concurrency: int = DEFAULT_CONCURRENCY,
    catalog_path: Path | None = None,
    max_boards: int | None = None,
    client: httpx.AsyncClient | None = None,
    policy: CrawlPolicy | None = None,
    priority_boards: frozenset[str] = frozenset(),
    owner: Owner | None = None,
    catch_up: bool = False,
) -> dict[str, Any]:
    """Crawl curated public ATS boards with bounded concurrency and SSRF allowlisting."""
    from . import history, inventory

    durable = history.get_history_db()
    if durable and owner is None:
        async with inventory.claim(durable) as lease:
            if lease is None:
                raise inventory.OwnershipLost("A public refresh owner is already active")
            return await refresh_live_index(concurrency=concurrency, catalog_path=catalog_path, max_boards=max_boards,
                                            client=client, policy=policy, priority_boards=priority_boards, owner=lease,
                                            catch_up=catch_up)
    if owner is not None and owner.db is not durable:
        raise inventory.OwnershipLost
    start_revision = LIVE_INDEX_STATE["inventory"]["revision"]
    boards = load_public_catalog(catalog_path)
    policy = policy or CrawlPolicy()
    previous_sweep = None
    if catch_up:
        if owner is None or not start_revision or LIVE_INDEX_STATE.get("last_error"):
            raise inventory.OwnershipLost("Catch-up requires a published inventory and its current owner")
        recovery = await inventory.blocking(owner.take_recovery, start_revision, history._stamp(policy.utc()))
        catalog = {(b["ats_type"], b["name"], b.get("slug", "")): b for b in boards if not b.get("link_only")}
        boards = [b for row in recovery
                  if (b := catalog.get((row["ats_type"], row["company_name"], row["ats_slug"])))]
        if not boards:
            return {"published": False, "scope": "catch_up", "boards_total": 0, "reason": "no_eligible_boards"}
        previous_sweep = recovery[0]["sweep_at"]
        concurrency = 1
    if priority_boards:
        boards.sort(key=lambda board: board["name"] not in priority_boards)
    if max_boards is not None:
        boards = boards[: max(0, max_boards)]

    if owner is None:
        await asyncio.to_thread(ensure_catalog_companies, boards)
        await asyncio.to_thread(_prune_closed)
    await asyncio.to_thread(_order_workday_boards, boards, priority_boards)
    t0 = time.time()
    started = utc_now()
    bounded = max(1, min(12, int(concurrency)))
    previous = LIVE_INDEX_STATE["by_ats"]
    for name in PUBLIC_PROVIDERS:
        policy.providers[name] = Provider(last_good_at=previous.get(name, {}).get("last_good_at"))

    if owner:
        for pause in await inventory.blocking(owner.pauses):
            policy.restore_pause(**pause)
        pause_lock = asyncio.Lock()

        async def save_pause(provider: str, cluster: str, deadline: str) -> None:
            # One lease holds one database session, including when multiple providers trip.
            async with pause_lock:
                try:
                    await inventory.blocking(owner.pause, provider, cluster, deadline)
                except history.database_errors() as exc:
                    raise inventory.OwnershipLost("Could not persist the provider cooldown") from exc

        policy.on_pause = save_pause

    scope = "catch_up" if catch_up else "selection" if max_boards is not None else "sweep"
    outcomes = Counter()
    LIVE_INDEX_STATE.update(
        {
            "running": True,
            "scope": scope,
            "boards_total": len(boards),
            "boards_done": 0,
            **_counts(outcomes),
            "live_jobs_indexed": 0,
            "last_started_at": started,
            "last_error": None,
            "by_ats": policy.metrics(),
        }
    )

    sem = asyncio.Semaphore(bounded)
    headers = {
        "User-Agent": "Ghostless-PublicIndex/3.0 (+https://github.com/hkedia08/ghostless)",
        "Accept": "application/json",
    }
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(
            headers=headers,
            trust_env=False,
            http2=False,
            follow_redirects=False,
            limits=httpx.Limits(max_connections=bounded * 2, max_keepalive_connections=bounded),
        )

    total_jobs = 0
    total_new = 0
    pending = tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024, mode="w+t", encoding="utf-8") if owner else None
    published = False

    try:
        batch_size = 12
        for idx in range(0, len(boards), batch_size):
            batch = boards[idx : idx + batch_size]
            results = await asyncio.gather(*(_fetch_single_board(client, sem, b, policy) for b in batch),
                                           return_exceptions=True)
            batch_res = []
            for board, result in zip(batch, results, strict=True):
                if isinstance(result, (asyncio.CancelledError, inventory.OwnershipLost)):
                    raise result
                if isinstance(result, Exception):
                    logger.warning("Board fetch failed (%s)", type(result).__name__)
                    policy.providers.setdefault(board["ats_type"].lower(), Provider()).boards_err += 1
                    result = (board, [], False)
                batch_res.append(result)
            outcomes.update(_outcome(*result) for result in batch_res)
            if owner and pending:
                # Bound memory without exposing in-flight batches or holding a SQL transaction
                # across network I/O. Preserve the check time, not the eventual commit time.
                await inventory.blocking(_stage_batch, owner, pending, utc_now(), batch_res)
                upserted = new_j = 0
            else:
                try:
                    _, _, upserted, new_j = await asyncio.to_thread(_persist_batch_results, batch_res)
                except sqlite3.Error:
                    # The batch transaction rolled back. Do not publish uncommitted successes.
                    for board, _, ok in batch_res:
                        if ok:
                            provider = board["ats_type"].lower()
                            state = policy.providers[provider]
                            state.boards_ok -= 1
                            state.boards_err += 1
                            if board.get("truncated"):
                                state.partial -= 1
                            state.last_good_at = LIVE_INDEX_STATE["by_ats"].get(provider, {}).get("last_good_at")
                    LIVE_INDEX_STATE.update(boards_err=LIVE_INDEX_STATE["boards_err"] + len(batch), boards_done=idx + len(batch))
                    raise
            LIVE_INDEX_STATE["by_ats"] = policy.metrics()
            total_jobs += upserted
            total_new += new_j
            LIVE_INDEX_STATE["boards_done"] = min(len(boards), idx + len(batch))
            LIVE_INDEX_STATE.update(_counts(outcomes))
            LIVE_INDEX_STATE["live_jobs_indexed"] = total_jobs
        from .seo import rebuild_seo_snapshot

        if owner and pending:
            try:
                total_jobs, total_new = await inventory.blocking(
                    _publish, owner, pending, boards, started, t0, _counts(outcomes), previous_sweep)
                LIVE_INDEX_STATE["live_jobs_indexed"] = total_jobs
                published = True
            except history.database_errors() as exc:
                await inventory.blocking(inventory.record_failure, start_revision, "publication_failed")
                logger.warning("Publication failed; retaining the previous inventory (%s)", type(exc).__name__)
        else:
            await asyncio.to_thread(_finish_crawl, started, t0, _counts(outcomes), total_new)
            await asyncio.to_thread(rebuild_seo_snapshot)
            published = True
    except Exception as exc:
        await inventory.blocking(inventory.record_failure, start_revision, "refresh_failed")
        logger.error("Live index refresh failed (%s)", type(exc).__name__)
        raise
    finally:
        policy.on_pause = None
        if pending:
            pending.close()
        LIVE_INDEX_STATE["by_ats"] = policy.metrics()
        if own_client and client is not None:
            await client.aclose()
        duration = round(time.time() - t0, 2)
        finished = utc_now()
        LIVE_INDEX_STATE["running"] = False
        LIVE_INDEX_STATE["last_finished_at"] = finished
        LIVE_INDEX_STATE["last_duration_sec"] = duration

    return {
        "published": published,
        "scope": scope,
        "boards_total": len(boards),
        "by_ats": policy.metrics(),
        **_counts(outcomes),
        "jobs_indexed": total_jobs,
        "new_jobs": total_new,
        "duration_sec": duration,
        "finished_at": finished,
    }


def _stage_batch(owner, pending, checked_at, results):
    owner.check()
    pending.write(json.dumps((checked_at, results), separators=(",", ":")) + "\n")


def _publish(owner, pending, boards, started, t0, counts, previous_sweep):
    from . import history, inventory, seo

    if not boards:
        raise ValueError("Cannot publish an empty catalog")
    total_jobs = total_new = 0
    sweep_at = previous_sweep or utc_now()
    with inventory._local_writer, closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_catalog_companies(boards, connection=conn)
        _prune_closed(conn)
        with owner.transaction() as tx:
            pending.seek(0)
            for line in pending:
                checked_at, batch = json.loads(line)
                for source, _, _ in batch:
                    source.update(_sweep_at=sweep_at, _catch_up=previous_sweep is not None)
                _, _, jobs, _ = _persist_batch_results(batch, connection=conn, checked_at=checked_at)
                total_jobs += jobs
                history.sync_board_batch_to_history(owner.db, batch, conn, tx)
            oldest = history.limit_retained(conn, datetime.now(UTC))
            total_new = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='NEW' AND is_synthetic=0 AND inventory_visible=1"
                " AND is_new_this_run=1 AND company_name IN (" + ",".join("?" for _ in boards) + ")",
                [b["name"] for b in boards]).fetchone()[0]
            _finish_crawl(started, t0, counts, total_new, conn, catch_up=previous_sweep is not None)
            history.compute_and_store_daily_metrics(owner.db, conn, tx)
            snap = seo.build_seo_snapshot(conn)
            version = inventory.publish(tx)
            version["oldest_incomplete_at"] = oldest
        # If this local commit fails after the durable commit, the next poll can still adopt it.
        seo.publish_snapshot(conn, snap, version)
    return total_jobs, total_new


def _prune_closed(connection=None):
    conn = connection or get_conn()
    try:
        cutoff = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute("DELETE FROM jobs WHERE status='CLOSED' AND last_seen_at < ?", (cutoff,))
        if connection is None:
            conn.commit()
    finally:
        if connection is None:
            conn.close()


def _finish_crawl(started, t0, counts, total_new, connection=None, *, catch_up=False):
    conn = connection or get_conn()
    try:
        active_total = conn.execute(f"SELECT COUNT(*) FROM jobs WHERE status = 'NEW' AND {visible_jobs_sql()}").fetchone()[0]
        hot_total = conn.execute(f"SELECT COUNT(*) FROM jobs WHERE status = 'NEW' AND fit_score >= 75 AND {visible_jobs_sql()}").fetchone()[0]
        conn.execute(
            """
            INSERT INTO runs (
                run_type, started_at, finished_at, duration_sec,
                companies_scanned, feeds_ok, feeds_err, total_jobs, new_jobs, hot_jobs,
                feeds_skipped, feeds_partial, feeds_partial_errors, feeds_link_only
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("catch_up" if catch_up else "live_index", started, utc_now(), round(time.time() - t0, 2),
             counts["boards_ok"] + counts["boards_err"], counts["boards_ok"], counts["boards_err"],
             active_total, total_new, hot_total, counts["boards_skipped"], counts["boards_partial"],
             counts["boards_partial_errors"], counts["boards_link_only"]),
        )
        if connection is None:
            conn.commit()
    finally:
        if connection is None:
            conn.close()


def initial_crawl_delay(interval_hours: float, snapshot_age: float | None, *, catalog_complete: bool = True) -> float:
    if catalog_complete and snapshot_age is not None and 0 <= snapshot_age < 4 * 3600:
        return max(60.0, interval_hours * 3600 - snapshot_age)
    return 5.0


def unattempted_boards() -> frozenset[str]:
    from .seo import get_seo_snapshot

    # Cooldown skips and link-only employers are not uninitialized catalog entries.
    snap = get_seo_snapshot()
    return frozenset(c.name for c in snap.companies.values() if not c.last_checked_at and c.health_ok) if snap else frozenset()


async def live_index_background_loop(interval_hours: float = DEFAULT_REFRESH_INTERVAL_HOURS, *, snapshot_age=None,
                                     missing_boards: frozenset[str] = frozenset()) -> None:
    """Followers only install published revisions; a single lease gates both kinds of scheduled work."""
    from . import history, inventory, saas

    db = history.get_history_db()
    if not db:
        inventory.unavailable()
        LIVE_INDEX_STATE.update(running=False, last_error="history_unavailable")
        return
    sleep_sec = max(300.0, float(interval_hours) * 3600.0)
    loop = asyncio.get_running_loop()
    next_scan = loop.time() + initial_crawl_delay(interval_hours, snapshot_age, catalog_complete=not missing_boards)
    interval = timedelta(minutes=max(5.0, float(os.getenv("SAAS_INBOX_CHECK_MINUTES", "30") or "30")))
    next_check = loop.time() + float(os.getenv("SAAS_INBOX_FIRST_DELAY_SECONDS", "60") or "60")
    recovery_checked = None
    try:
        while True:
            local_revision = LIVE_INDEX_STATE["inventory"]["revision"]
            try:
                async with inventory.claim(db) as owner:
                    while owner:
                        local_revision = LIVE_INDEX_STATE["inventory"]["revision"]
                        revision = await inventory.blocking(owner.revision)
                        if revision != local_revision:
                            break  # A predecessor published between the last poll and acquisition.
                        if revision and LIVE_INDEX_STATE.get("last_error") == inventory.SYNC_FAILED:
                            await inventory.blocking(inventory.follow, db)
                        else:
                            await inventory.blocking(inventory.expire_local)
                        if loop.time() >= next_scan:
                            result = await refresh_live_index(priority_boards=missing_boards, owner=owner)
                            if result["published"]:
                                local_revision = LIVE_INDEX_STATE["inventory"]["revision"]
                                missing_boards = frozenset()
                            next_scan = loop.time() + sleep_sec
                        elif (not LIVE_INDEX_STATE.get("last_error") and local_revision and recovery_checked != local_revision
                              and next_scan - loop.time() > CHALLENGE_COOLDOWN
                              and (due := LIVE_INDEX_STATE["inventory"].get("next_recovery_at")) and due <= utc_now()):
                            # Never shift the regular sweep or trigger delivery from the catch-up itself.
                            recovery_checked = local_revision
                            await refresh_live_index(owner=owner, catch_up=True)
                            local_revision = LIVE_INDEX_STATE["inventory"]["revision"]
                        # A withheld check stays due, including on the first safe publication.
                        if (saas.RUNTIME.ready and saas.RUNTIME.db is db and loop.time() >= next_check
                                and await inventory.blocking(inventory.notifications_ready, owner, LIVE_INDEX_STATE)):
                            await inventory.blocking(inventory.notify, owner, interval, LIVE_INDEX_STATE)
                            next_check = loop.time() + interval.total_seconds()
                        await asyncio.sleep(min(inventory.POLL_SECONDS, max(0, next_scan - loop.time())))
                age = await inventory.blocking(inventory.follow, db)
                if age is not None:
                    LIVE_INDEX_STATE["running"] = False
                    missing_boards = unattempted_boards()
                    due = loop.time() + initial_crawl_delay(interval_hours, age, catalog_complete=not missing_boards)
                    next_scan = min(next_scan, due) if missing_boards else due
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await inventory.blocking(inventory.record_failure, local_revision)
                LIVE_INDEX_STATE["running"] = False
                logger.warning("Index coordination interrupted (%s); rechecking ownership", type(exc).__name__)
            await asyncio.sleep(inventory.POLL_SECONDS)
    except asyncio.CancelledError:
        return
    finally:
        LIVE_INDEX_STATE["running"] = False


def flagged_split(total: int, ghost_count: int, stale: int) -> dict[str, int | float]:
    # Ghost X-Ray flags by age OR update gap. Count overlaps only in the older bucket.
    refreshed = ghost_count - stale
    return {
        "stale_over45_count": stale,
        "stale_over45_pct": round(100 * stale / total, 1) if total else 0.0,
        "refreshed_under45_count": refreshed,
        "refreshed_under45_pct": round(100 * refreshed / total, 1) if total else 0.0,
    }


def company_summaries(conn, *, public: bool = False) -> list[dict[str, Any]]:
    visible = "j.is_synthetic=0 AND j.inventory_visible=1" if public else visible_jobs_sql("j")
    rows = conn.execute(
        f"""SELECT j.company_name, j.days_open, j.date_known, j.freshness_tier, j.repost_count, j.age_floor_since,
                   {UNCONFIRMED_RECENT_SQL} AS unconfirmed_recent,
                   c.tier, c.ats_type, c.domain, c.career_url, c.comp_band
            FROM jobs j JOIN companies c ON c.name = j.company_name
            WHERE j.status='NEW' AND {visible}"""
    )
    grouped: dict[str, dict[str, Any]] = {}
    for r in rows:
        cname = r["company_name"]
        days = r["days_open"] if r["date_known"] else None
        tier_val = r["freshness_tier"]
        reposts = int(r["repost_count"] or 0)

        entry = grouped.get(cname)
        if entry is None:
            entry = {
                "company_name": cname,
                "tier": r["tier"] or "",
                "ats_type": r["ats_type"] or "",
                "domain": r["domain"] or "",
                "career_url": _safe_http_url(r["career_url"]),
                "comp_band": r["comp_band"] or "",
                "days_list": [],
                "total_open": 0,
                "fresh_tier_count": 0,
                "active_count": 0,
                "aging_count": 0,
                "fresh_7d": 0,
                "fresh_72h": 0,
                "unconfirmed_recent_count": 0,
                "ghost_count": 0,
                "stale_over45_count": 0,
                "reposted_jobs": 0,
            }
            grouped[cname] = entry

        entry["total_open"] += 1
        if days is None:
            continue
        if not r["age_floor_since"]:
            entry["days_list"].append(days)
        if reposts > 0:
            entry["reposted_jobs"] += 1
        if r["unconfirmed_recent"]:
            entry["unconfirmed_recent_count"] += 1
            continue
        # A recently updated listing may be ACTIVE despite being at most three days old.
        entry["fresh_tier_count"] += int(tier_val == "FRESH" and 0 <= days <= 3)
        entry["active_count"] += int(tier_val == "ACTIVE")
        entry["aging_count"] += int(tier_val == "AGING")
        if tier_val == "GHOST":
            entry["ghost_count"] += 1
            entry["stale_over45_count"] += int(days > GHOST_AGE_THRESHOLD_DAYS)
        elif tier_val in ("FRESH", "ACTIVE") and 0 <= days <= 7 and not r["age_floor_since"]:
            entry["fresh_7d"] += 1
            if days <= 3:
                entry["fresh_72h"] += 1

    leaderboard: list[dict[str, Any]] = []
    for entry in grouped.values():
        total_open = entry["total_open"]
        fresh_pct = round((entry["fresh_7d"] / total_open) * 100.0, 1)
        fresh_72h_pct = round((entry["fresh_72h"] / total_open) * 100.0, 1)
        ghost_pct = round((entry["ghost_count"] / total_open) * 100.0, 1)
        median_days = round(float(statistics.median(entry["days_list"])), 1) if entry["days_list"] else None
        # The legacy raw grade measures the dates on file; incomplete boards are not ranked.
        date_pct = round(100 * (entry["fresh_7d"] + entry["unconfirmed_recent_count"]) / total_open, 1)
        grade = compute_company_grade(date_pct, ghost_pct, median_days)

        leaderboard.append(
            {
                "company_name": entry["company_name"],
                "tier": entry["tier"],
                "ats_type": entry["ats_type"],
                "domain": entry["domain"],
                "career_url": entry["career_url"],
                "comp_band": entry["comp_band"],
                "total_open": total_open,
                "fresh_tier_count": entry["fresh_tier_count"],
                "active_count": entry["active_count"],
                "aging_count": entry["aging_count"],
                "fresh_count": entry["fresh_7d"],
                "fresh_72h_count": entry["fresh_72h"],
                "unconfirmed_recent_count": entry["unconfirmed_recent_count"],
                "fresh_pct": fresh_pct,
                "fresh_72h_pct": fresh_72h_pct,
                "ghost_count": entry["ghost_count"],
                "ghost_pct": ghost_pct,
                **flagged_split(total_open, entry["ghost_count"], entry["stale_over45_count"]),
                "reposted_jobs": entry["reposted_jobs"],
                "median_days_open": median_days,
                "health_grade": grade,
            }
        )

    return leaderboard


def query_ghost_index(
    *, q: str = "", sort: str = "ghost_pct", min_jobs: int = 1, limit: int = 100,
) -> dict[str, Any]:
    conn = get_conn(read_only=True)
    try:
        if visible_jobs_sql() == "1=1" or conn.execute("SELECT dirty FROM index_cache WHERE id=1").fetchone()[0]:
            summaries = company_summaries(conn)
        else:
            summaries = [json.loads(r[0]) for r in conn.execute("SELECT summary FROM company_ghost_stats")]
            if summaries and "unconfirmed_recent_count" not in summaries[0]:
                summaries = company_summaries(conn)
    finally:
        conn.close()
    term = q.strip().lower()
    leaderboard = [r for r in summaries if r["total_open"] >= max(1, min_jobs)
                   and (term in r["company_name"].lower() or term in r["domain"].lower())]
    total_open_all = sum(r["total_open"] for r in leaderboard)
    total_fresh_all = sum(r["fresh_count"] for r in leaderboard)
    total_ghost_all = sum(r["ghost_count"] for r in leaderboard)
    total_stale = sum(r["stale_over45_count"] for r in leaderboard)
    sort_key = {
        "ghost_pct": lambda x: (-x["ghost_pct"], -x["ghost_count"], -x["total_open"], x["company_name"]),
        "fresh_pct": lambda x: (-x["fresh_pct"], -x["fresh_count"], x["median_days_open"] is None, x["median_days_open"], x["company_name"]),
        "total_open": lambda x: (-x["total_open"], x["ghost_pct"], x["company_name"]),
        "median_days_open": lambda x: (x["median_days_open"] is None, -(x["median_days_open"] or 0), -x["ghost_pct"], x["company_name"]),
        "cleanest": lambda x: (x["ghost_pct"], -x["fresh_pct"], x["median_days_open"] is None, x["median_days_open"], -x["total_open"]),
    }.get(sort, lambda x: (-x["ghost_pct"], -x["total_open"], x["company_name"]))

    leaderboard.sort(key=sort_key)
    items = leaderboard[: max(1, min(500, int(limit)))]

    return {
        "generated_at": utc_now(),
        "total_companies": len(leaderboard),
        "total_open_roles": total_open_all,
        "ghost_count": total_ghost_all,
        **flagged_split(total_open_all, total_ghost_all, total_stale),
        "overall_fresh_pct": round((total_fresh_all / total_open_all) * 100.0, 1) if total_open_all else 0.0,
        "overall_ghost_pct": round((total_ghost_all / total_open_all) * 100.0, 1) if total_open_all else 0.0,
        "allowed_ats_hosts": list(public_ats_hosts()),
        "items": items,
    }
