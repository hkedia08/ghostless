"""Live Public Index engine (`JOBOS_LIVE_INDEX=1`): SSRF-safe ATS crawler, cold-boot seed, and Ghost Index queries."""

from __future__ import annotations

import asyncio
import json
import statistics
import time
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Any

import httpx

from .bootstrap import norm_name
from .db import ROOT_DIR, get_conn, init_db, utc_now
from .ghost_xray import (
    ALLOWED_ATS_HOSTS,
    compute_company_grade,
    compute_ghost_xray,
    validate_ats_url,
)
from .scanner import (
    classify_region,
    make_job_hash,
    parse_age_days,
    parse_jobs_from_response,
    score_public_job,
)

PUBLIC_INDEX_PATH = ROOT_DIR / "feeds" / "public_index.json"
DEFAULT_REFRESH_INTERVAL_HOURS = 6.0
DEFAULT_CONCURRENCY = 10

LIVE_INDEX_STATE: dict[str, Any] = {
    "running": False,
    "boards_total": 0,
    "boards_done": 0,
    "boards_ok": 0,
    "boards_err": 0,
    "live_jobs_indexed": 0,
    "seeded_only": False,
    "last_started_at": None,
    "last_finished_at": None,
    "last_duration_sec": None,
    "last_error": None,
}

# Cold-boot fallback snapshot (strictly replaced as soon as first live ATS batch lands)
_COLD_BOOT_FALLBACK_JOBS = [
    (
        "Stripe",
        "Senior Backend Engineer, Payments Core",
        "Bengaluru, India (Hybrid)",
        "India",
        "greenhouse",
        1,
        0,
        "₹65L–₹90L",
        "https://stripe.com/jobs",
    ),
    (
        "Databricks",
        "Senior Software Engineer, Distributed Storage",
        "Bengaluru, India",
        "India",
        "greenhouse",
        0,
        0,
        "₹70L–₹1.0Cr",
        "https://www.databricks.com/company/careers",
    ),
    (
        "OpenAI",
        "Software Engineer, Inference Runtime",
        "San Francisco, CA",
        "US",
        "ashby",
        2,
        0,
        "$280k–$420k",
        "https://openai.com/careers",
    ),
    (
        "Anthropic",
        "Systems Engineer, Model Safety Infrastructure",
        "San Francisco, CA / London",
        "US",
        "greenhouse",
        1,
        0,
        "$260k–$400k",
        "https://www.anthropic.com/careers",
    ),
    (
        "Cloudflare",
        "Systems Engineer, Rust / Edge Networking",
        "London, UK (Hybrid)",
        "Europe",
        "greenhouse",
        3,
        0,
        "£110k–£150k",
        "https://www.cloudflare.com/careers",
    ),
    (
        "Linear",
        "Senior Product Engineer, Sync Engine",
        "Global Remote",
        "Remote",
        "ashby",
        1,
        0,
        "$190k–$260k",
        "https://linear.app/careers",
    ),
    (
        "Supabase",
        "Database Systems Engineer (Postgres / Go)",
        "Remote (Worldwide)",
        "Remote",
        "ashby",
        0,
        0,
        "$185k–$245k",
        "https://supabase.com/careers",
    ),
    (
        "Razorpay",
        "Senior Software Engineer, Core Payments",
        "Bengaluru, India",
        "India",
        "greenhouse",
        2,
        0,
        "₹45L–₹72L",
        "https://razorpay.com/jobs",
    ),
    (
        "Vercel",
        "Staff Infrastructure Engineer, Edge Network",
        "Remote (US / Europe)",
        "Remote",
        "greenhouse",
        9,
        0,
        "$210k–$290k",
        "https://vercel.com/careers",
    ),
    (
        "Datadog",
        "Software Engineer, Distributed Tracing",
        "Paris, France",
        "Europe",
        "greenhouse",
        14,
        0,
        "€95k–€145k",
        "https://careers.datadoghq.com",
    ),
    (
        "Coinbase",
        "Senior Backend Engineer, Exchange Core",
        "Remote, India",
        "India",
        "greenhouse",
        28,
        0,
        "₹55L–₹85L",
        "https://www.coinbase.com/careers",
    ),
    (
        "Snowflake",
        "Distributed Systems Engineer, Query Optimizer",
        "Bellevue, WA",
        "US",
        "ashby",
        52,
        34,
        "$210k–$310k",
        "https://careers.snowflake.com",
    ),
]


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
        try:
            clean_url = validate_ats_url(url)
        except ValueError:
            continue
        item = dict(b)
        item["url"] = clean_url
        validated.append(item)
    return validated


def ensure_catalog_companies(boards: list[dict[str, Any]]) -> int:
    """Upsert catalog companies into SQLite so directory & stats are populated immediately."""
    init_db()
    conn = get_conn()
    now = utc_now()
    try:
        for b in boards:
            name = str(b["name"]).strip()
            ats_type = str(b["ats_type"]).strip().lower()
            cfg = [{"type": ats_type, "slug": b.get("slug", ""), "url": b["url"], "region": "Global"}]
            conn.execute(
                """
                INSERT INTO companies (
                    name, norm_name, tier, domain, comp_band, market, career_url,
                    ats_type, ats_configs_json, regions, tracker_status, health_ok, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Not Applied', 1, ?)
                ON CONFLICT(name) DO UPDATE SET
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
                    b.get("career_url", ""),
                    ats_type,
                    json.dumps(cfg),
                    b.get("regions", "Global"),
                    now,
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return len(boards)


def seed_cold_boot_fallback(boards: list[dict[str, Any]] | None = None) -> dict[str, int]:
    """Populate instant zero-PII seed rows if DB is empty so cold-boot visitors never see an empty screen."""
    init_db()
    catalog = boards if boards is not None else load_public_catalog()
    ensure_catalog_companies(catalog)

    conn = get_conn()
    try:
        existing = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'NEW'").fetchone()[0]
        if existing > 0:
            LIVE_INDEX_STATE["boards_total"] = len(catalog)
            return {"seeded": 0, "existing": existing}

        now = utc_now()
        today = datetime.now(UTC)
        comp_rows = {
            r["name"]: dict(r) for r in conn.execute("SELECT name, tier, domain, comp_band FROM companies").fetchall()
        }

        inserted = 0
        for cname, title, loc, region, ats_type, days_open, gap_days, salary, base_url in _COLD_BOOT_FALLBACK_JOBS:
            comp = comp_rows.get(cname, {"name": cname, "tier": "Tier 1 - Tech"})
            pub_dt = today - timedelta(days=days_open)
            upd_dt = pub_dt + timedelta(days=gap_days) if gap_days > 0 else pub_dt
            pub_iso = pub_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            upd_iso = upd_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            xray = compute_ghost_xray(pub_iso, upd_iso, now, age_days_fallback=days_open, now=today)
            score, label, lane, wmode, reasons = score_public_job(
                comp,
                title,
                loc,
                ats_type,
                days_open=xray["days_open"],
                freshness_tier=xray["freshness_tier"],
                repost_count=1 if gap_days >= 21 else 0,
            )
            url = f"{base_url}?ghostless_seed={inserted + 1}"
            jhash = make_job_hash(cname, title, url)
            snippet = f"{title} at {cname} ({loc}). Direct ATS engineering role covering backend, distributed systems, cloud infrastructure, Python, Go, TypeScript, and reliability."
            conn.execute(
                """
                INSERT OR REPLACE INTO jobs (
                    job_hash, company_name, tier, ats_type, title, location, region, url,
                    posted_at, first_published_at, updated_at, first_seen_at, last_seen_at,
                    fit_score, fit_label, apply_lane, status, is_new_this_run,
                    age_days, days_open, repost_count, freshness_tier, ghost_reason,
                    work_mode, fit_reasons, salary_text, department, description_snippet
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Engineering', ?)
                """,
                (
                    jhash,
                    cname,
                    comp["tier"],
                    ats_type,
                    title,
                    loc,
                    region,
                    url,
                    pub_dt.strftime("%Y-%m-%d"),
                    xray["first_published_at"],
                    xray["updated_at"],
                    now,
                    now,
                    max(10, score),
                    label or "GOOD",
                    lane or "AUTO_FORM",
                    1 if days_open <= 3 else 0,
                    xray["days_open"],
                    xray["days_open"],
                    1 if gap_days >= 21 else xray["repost_count"],
                    xray["freshness_tier"],
                    xray["ghost_reason"],
                    wmode or "Hybrid",
                    reasons or "Curated",
                    salary,
                    snippet,
                ),
            )
            inserted += 1

        conn.execute(
            """
            UPDATE companies
            SET jobs_found = (SELECT COUNT(*) FROM jobs WHERE jobs.company_name = companies.name AND jobs.status = 'NEW')
            """
        )
        conn.commit()
        LIVE_INDEX_STATE["boards_total"] = len(catalog)
        LIVE_INDEX_STATE["seeded_only"] = True
        return {"seeded": inserted, "existing": 0}
    finally:
        conn.close()


async def _fetch_single_board(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    board: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    url = validate_ats_url(board["url"])
    ats_type = str(board["ats_type"]).lower()
    cfg = {"type": ats_type, "slug": board.get("slug", ""), "url": url}
    async with sem:
        for attempt in range(2):
            try:
                resp = await client.get(url, timeout=10.0, follow_redirects=False)
                if resp.status_code == 429 and attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                if resp.status_code != 200:
                    return (board, [], False)
                jobs = parse_jobs_from_response(ats_type, cfg, resp.text, resp.status_code)
                return (board, jobs, True)
            except Exception:
                if attempt == 0:
                    await asyncio.sleep(0.35)
        return (board, [], False)


def _persist_batch_results(
    batch_results: list[tuple[dict[str, Any], list[dict[str, Any]], bool]],
    *,
    clear_seed_fallback: bool = False,
) -> tuple[int, int, int, int]:
    """Write a batch of crawled ATS boards to SQLite with Ghost X-Ray tracking."""
    now = utc_now()
    ref_now = datetime.now(UTC)
    conn = get_conn()
    cur = conn.cursor()
    ok_boards = 0
    err_boards = 0
    jobs_upserted = 0
    new_jobs = 0
    try:
        if clear_seed_fallback:
            cur.execute("DELETE FROM jobs WHERE url LIKE '%?ghostless_seed=%'")

        for board, raw_jobs, ok in batch_results:
            cname = str(board["name"]).strip()
            ats_type = str(board["ats_type"]).strip().lower()
            if not ok:
                err_boards += 1
                cur.execute(
                    "UPDATE companies SET health_ok=0, fail_streak=fail_streak+1, last_checked_at=? WHERE name=?",
                    (now, cname),
                )
                continue

            ok_boards += 1
            comp_matched = 0
            for j in raw_jobs:
                title = str(j.get("title") or "").strip()
                url = str(j.get("url") or "").strip()
                if not title or not url:
                    continue
                loc = str(j.get("location") or "").strip()
                posted = str(j.get("posted_at") or "").strip()
                first_pub = str(j.get("first_published_at") or posted).strip()
                upd_at = str(j.get("updated_at") or first_pub).strip()
                sal = str(j.get("salary_text") or "").strip()
                dept = str(j.get("department") or "").strip()
                snippet = str(j.get("description_snippet") or "").strip()

                age_fallback = parse_age_days(posted)
                jhash = make_job_hash(cname, title, url)
                existing = cur.execute(
                    "SELECT first_seen_at, first_published_at, updated_at, repost_count FROM jobs WHERE job_hash = ?",
                    (jhash,),
                ).fetchone()

                if existing is None:
                    xray = compute_ghost_xray(first_pub, upd_at, now, age_days_fallback=age_fallback, now=ref_now)
                else:
                    orig_pub = existing["first_published_at"] or first_pub
                    xray = compute_ghost_xray(
                        orig_pub,
                        upd_at,
                        existing["first_seen_at"],
                        prev_updated_at=existing["updated_at"],
                        prev_repost_count=existing["repost_count"] or 0,
                        age_days_fallback=age_fallback,
                        now=ref_now,
                    )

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

                region = classify_region(loc)
                comp_matched += 1
                jobs_upserted += 1

                if existing is None:
                    new_jobs += 1
                    cur.execute(
                        """
                        INSERT INTO jobs (
                            job_hash, company_name, tier, ats_type, title, location, region, url,
                            posted_at, first_published_at, updated_at, first_seen_at, last_seen_at,
                            fit_score, fit_label, apply_lane, status, is_new_this_run,
                            age_days, days_open, repost_count, freshness_tier, ghost_reason,
                            work_mode, fit_reasons, salary_text, department, description_snippet
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                            xray["repost_count"],
                            xray["freshness_tier"],
                            xray["ghost_reason"],
                            wmode,
                            reasons,
                            sal,
                            dept,
                            snippet,
                        ),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE jobs
                        SET last_seen_at=?, location=?, region=?, posted_at=?,
                            first_published_at=?, updated_at=?, age_days=?, days_open=?,
                            repost_count=?, freshness_tier=?, ghost_reason=?,
                            fit_score=?, fit_label=?, apply_lane=?, work_mode=?,
                            fit_reasons=?, salary_text=?, department=?, description_snippet=?,
                            status='NEW', is_new_this_run=0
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
                            jhash,
                        ),
                    )

            cur.execute(
                "UPDATE companies SET health_ok=1, fail_streak=0, last_checked_at=?, jobs_found=? WHERE name=?",
                (now, comp_matched, cname),
            )
            cur.execute(
                "UPDATE jobs SET status='CLOSED' WHERE company_name=? AND status='NEW' AND last_seen_at < ?",
                (cname, now),
            )

        conn.commit()
    finally:
        conn.close()
    return (ok_boards, err_boards, jobs_upserted, new_jobs)


async def refresh_live_index(
    *,
    concurrency: int = DEFAULT_CONCURRENCY,
    catalog_path: Path | None = None,
    max_boards: int | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Crawl curated public ATS boards with bounded concurrency and SSRF allowlisting."""
    boards = load_public_catalog(catalog_path)
    if max_boards is not None:
        boards = boards[: max(0, max_boards)]

    ensure_catalog_companies(boards)
    t0 = time.time()
    started = utc_now()
    bounded = max(1, min(12, int(concurrency)))

    LIVE_INDEX_STATE.update(
        {
            "running": True,
            "boards_total": len(boards),
            "boards_done": 0,
            "boards_ok": 0,
            "boards_err": 0,
            "last_started_at": started,
            "last_error": None,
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
            http2=False,
            follow_redirects=False,
            limits=httpx.Limits(max_connections=bounded * 2, max_keepalive_connections=bounded),
        )

    total_ok = 0
    total_err = 0
    total_jobs = 0
    total_new = 0
    cleared_seed = False

    try:
        batch_size = 12
        for idx in range(0, len(boards), batch_size):
            batch = boards[idx : idx + batch_size]
            batch_res = await asyncio.gather(*(_fetch_single_board(client, sem, b) for b in batch))
            has_live_jobs = any(ok and len(raw) > 0 for _, raw, ok in batch_res)
            ok_b, err_b, upserted, new_j = _persist_batch_results(
                batch_res,
                clear_seed_fallback=(not cleared_seed and has_live_jobs),
            )
            if has_live_jobs:
                cleared_seed = True
                LIVE_INDEX_STATE["seeded_only"] = False
            total_ok += ok_b
            total_err += err_b
            total_jobs += upserted
            total_new += new_j
            LIVE_INDEX_STATE["boards_done"] = min(len(boards), idx + len(batch))
            LIVE_INDEX_STATE["boards_ok"] = total_ok
            LIVE_INDEX_STATE["boards_err"] = total_err
            LIVE_INDEX_STATE["live_jobs_indexed"] = total_jobs
    except Exception as exc:
        LIVE_INDEX_STATE["last_error"] = str(exc)
        raise
    finally:
        if own_client and client is not None:
            await client.aclose()
        duration = round(time.time() - t0, 2)
        finished = utc_now()
        LIVE_INDEX_STATE["running"] = False
        LIVE_INDEX_STATE["last_finished_at"] = finished
        LIVE_INDEX_STATE["last_duration_sec"] = duration

    conn = get_conn()
    try:
        active_total = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'NEW'").fetchone()[0]
        hot_total = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'NEW' AND fit_score >= 75").fetchone()[0]
        conn.execute(
            """
            INSERT INTO runs (
                run_type, started_at, finished_at, duration_sec,
                companies_scanned, feeds_ok, feeds_err, total_jobs, new_jobs, hot_jobs
            ) VALUES ('live_index', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (started, finished, duration, len(boards), total_ok, total_err, active_total, total_new, hot_total),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "boards_total": len(boards),
        "boards_ok": total_ok,
        "boards_err": total_err,
        "jobs_indexed": total_jobs,
        "new_jobs": total_new,
        "duration_sec": duration,
        "finished_at": finished,
    }


async def live_index_background_loop(interval_hours: float = DEFAULT_REFRESH_INTERVAL_HOURS) -> None:
    """Non-blocking background ATS refresh loop (starts on boot, refreshes every 6h)."""
    sleep_sec = max(300.0, float(interval_hours) * 3600.0)
    try:
        await asyncio.sleep(1.0)
        while True:
            try:
                await refresh_live_index(concurrency=DEFAULT_CONCURRENCY)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LIVE_INDEX_STATE["last_error"] = str(exc)
            await asyncio.sleep(sleep_sec)
    except asyncio.CancelledError:
        return


def query_ghost_index(
    *,
    q: str = "",
    sort: str = "ghost_pct",
    min_jobs: int = 1,
    limit: int = 100,
) -> dict[str, Any]:
    """Compute the public Ghost Index company leaderboard directly from SQLite."""
    conn = get_conn()
    try:
        params: list[Any] = []
        where = ["j.status = 'NEW'"]
        if q.strip():
            like = f"%{q.strip().lower()}%"
            where.append("(LOWER(j.company_name) LIKE ? OR LOWER(c.domain) LIKE ?)")
            params.extend([like, like])

        rows = conn.execute(
            f"""
            SELECT j.company_name, j.days_open, j.age_days, j.freshness_tier, j.repost_count,
                   c.tier, c.ats_type, c.domain, c.career_url, c.comp_band
            FROM jobs j
            JOIN companies c ON c.name = j.company_name
            WHERE {" AND ".join(where)}
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    grouped: dict[str, dict[str, Any]] = {}
    for r in rows:
        cname = r["company_name"]
        days = int(r["days_open"] if r["days_open"] is not None else (r["age_days"] or 0))
        if days >= 900:
            days = 0
        tier_val = str(r["freshness_tier"] or "ACTIVE").upper()
        reposts = int(r["repost_count"] or 0)

        entry = grouped.get(cname)
        if entry is None:
            entry = {
                "company_name": cname,
                "tier": r["tier"] or "",
                "ats_type": r["ats_type"] or "",
                "domain": r["domain"] or "",
                "career_url": r["career_url"] or "",
                "comp_band": r["comp_band"] or "",
                "days_list": [],
                "fresh_7d": 0,
                "fresh_72h": 0,
                "ghost_count": 0,
                "reposted_jobs": 0,
            }
            grouped[cname] = entry

        entry["days_list"].append(days)
        if tier_val == "GHOST":
            entry["ghost_count"] += 1
        elif days <= 7:
            entry["fresh_7d"] += 1
            if days <= 3:
                entry["fresh_72h"] += 1
        if reposts > 0:
            entry["reposted_jobs"] += 1

    leaderboard: list[dict[str, Any]] = []
    total_open_all = 0
    total_fresh_all = 0
    total_ghost_all = 0

    for entry in grouped.values():
        total_open = len(entry["days_list"])
        if total_open < max(1, int(min_jobs)):
            continue
        fresh_pct = round((entry["fresh_7d"] / total_open) * 100.0, 1)
        fresh_72h_pct = round((entry["fresh_72h"] / total_open) * 100.0, 1)
        ghost_pct = round((entry["ghost_count"] / total_open) * 100.0, 1)
        median_days = round(float(statistics.median(entry["days_list"])), 1)
        grade = compute_company_grade(fresh_pct, ghost_pct, median_days)

        total_open_all += total_open
        total_fresh_all += entry["fresh_7d"]
        total_ghost_all += entry["ghost_count"]

        leaderboard.append(
            {
                "company_name": entry["company_name"],
                "tier": entry["tier"],
                "ats_type": entry["ats_type"],
                "domain": entry["domain"],
                "career_url": entry["career_url"],
                "comp_band": entry["comp_band"],
                "total_open": total_open,
                "fresh_count": entry["fresh_7d"],
                "fresh_72h_count": entry["fresh_72h"],
                "fresh_pct": fresh_pct,
                "fresh_72h_pct": fresh_72h_pct,
                "ghost_count": entry["ghost_count"],
                "ghost_pct": ghost_pct,
                "reposted_jobs": entry["reposted_jobs"],
                "median_days_open": median_days,
                "health_grade": grade,
            }
        )

    sort_key = {
        "ghost_pct": lambda x: (-x["ghost_pct"], -x["ghost_count"], -x["total_open"], x["company_name"]),
        "fresh_pct": lambda x: (-x["fresh_pct"], -x["fresh_count"], x["median_days_open"], x["company_name"]),
        "total_open": lambda x: (-x["total_open"], x["ghost_pct"], x["company_name"]),
        "median_days_open": lambda x: (-x["median_days_open"], -x["ghost_pct"], x["company_name"]),
        "cleanest": lambda x: (x["ghost_pct"], -x["fresh_pct"], x["median_days_open"], -x["total_open"]),
    }.get(sort, lambda x: (-x["ghost_pct"], -x["total_open"], x["company_name"]))

    leaderboard.sort(key=sort_key)
    items = leaderboard[: max(1, min(500, int(limit)))]

    return {
        "generated_at": utc_now(),
        "total_companies": len(leaderboard),
        "total_open_roles": total_open_all,
        "overall_fresh_pct": round((total_fresh_all / total_open_all) * 100.0, 1) if total_open_all else 0.0,
        "overall_ghost_pct": round((total_ghost_all / total_open_all) * 100.0, 1) if total_open_all else 0.0,
        "allowed_ats_hosts": sorted(ALLOWED_ATS_HOSTS),
        "items": items,
    }
