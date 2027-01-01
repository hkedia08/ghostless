"""Durable public observations. Request handlers read only the local SQLite mirror."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import statistics
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta

from .db import active_db_path, get_conn
from .ghost_xray import _safe_http_url, compute_ghost_xray, parse_iso_datetime
from .saas.config import _valid_database_url
from .saas.storage import Database, Tx, pool_errors
from .scanner import normalize_location, rescore_public_job
from .workday_cxs import parse_workday_posted_on, verified_prefix

logger = logging.getLogger(__name__)
_db: Database | None = None
_owned = False
_LOCK = 7262_0004
_REQUISITION = re.compile(r"(?:\s*[-–—|/]\s*|\s*[(\[]\s*)(?:req(?:uisition)?|job|role|ref)?"
                          r"\s*#?[a-z]{0,4}-?\d{3,}[a-z0-9-]*\s*[)\]]?$", re.I)
_FIELDS = ("ats_type", "company_slug", "external_job_id", "company_name", "job_hash", "title_location_hash",
           "title", "location", "region", "work_mode", "url", "department", "salary_text", "posted_at",
           "fit_score", "fit_label", "apply_lane", "fit_reasons", "description_snippet")
_SIGNALS = ("days_open", "date_known", "freshness_tier", "ghost_reason", "repost_count")
_OBSERVED = ("first_seen_at", "reappearance_count", "lineage_repost_count", "lineage_first_seen_at", "updated_at_changes")
_MIRROR = (*_OBSERVED, "first_published_at", "updated_at", *_SIGNALS, "age_days", "age_floor_since")
_SCORE = ("fit_score", "fit_label", "fit_reasons")
# A legacy writer can change v7 rows without maintaining the optional refresh metadata.
# Only use a disposition that still belongs to this feed and this attempt.
BOARD_STATES = """
    SELECT b.*, r.cooldown_until, r.recovery_pending, r.sweep_at,
        CASE WHEN b.health_ok=1 AND b.truncated=0 AND b.fail_streak=0 THEN 'complete'
             WHEN r.check_status IN ('skipped','link_only') THEN r.check_status
             WHEN b.fail_streak>0 THEN 'failed'
             WHEN b.truncated=1 THEN CASE WHEN r.check_status='partial_error' THEN 'partial_error' ELSE 'partial' END
             ELSE 'failed' END AS check_status
    FROM board_crawl_state b LEFT JOIN board_refresh_v1 r
      ON r.ats_type=b.ats_type AND r.company_slug=b.company_slug
      AND r.ats_slug=b.ats_slug AND r.last_checked_at=b.last_checked_at
"""


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def history_url(*, cli: bool = False) -> str:
    url = (os.getenv("SAAS_DATABASE_URL") if cli and os.getenv("SAAS_ENABLED") == "1" else None)
    url = url or os.getenv("GHOSTLESS_HISTORY_DATABASE_URL") or os.getenv("DATABASE_URL")
    if cli and not url:
        url = os.getenv("SAAS_DATABASE_URL")
    url = url or "sqlite:///" + str(active_db_path().with_name("ghostless_history.db"))
    if not _valid_database_url(url):
        raise ValueError("Invalid history database configuration")
    return url


def database_errors() -> tuple[type[Exception], ...]:
    errors = (sqlite3.Error, OSError, TimeoutError, *pool_errors())
    try:
        from psycopg import Error
    except ImportError:
        return errors
    return (*errors, Error)


def open_history_db(shared: Database | None) -> Database | None:
    global _db, _owned
    _db, _owned = shared, False
    if shared is not None:
        return shared
    try:
        _db = Database(history_url(), history_only=True)
        _owned = True
        _db.migrate()
    except (*database_errors(), RuntimeError, ValueError, ImportError) as exc:
        logger.warning("History storage unavailable (%s)", type(exc).__name__)
        close_history_db()
    return _db


def get_history_db() -> Database | None:
    return _db


def close_history_db() -> None:
    global _db, _owned
    if _db and _owned:
        _db.close()
    _db, _owned = None, False


def make_title_location_hash(company_slug: str, title: str, location: str) -> str:
    title = _REQUISITION.sub("", title.strip())
    place = re.sub(r"\s*\((?:remote|hybrid|on-?site)\)$", "", normalize_location(location), flags=re.I)
    parts = [re.sub(r"[^\w+#]+", " ", text.casefold()).strip() for text in (company_slug, title, place)]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:24]


def _upsert(tx: Tx, table: str, rows: list[dict], keys: tuple[str, ...]) -> None:
    if rows:
        assignments = ",".join(f"{k}=excluded.{k}" for k in rows[0] if k not in keys)
        tx.insert_many(table, rows, f"({','.join(keys)}) DO UPDATE SET {assignments}")


def _evidence(row: dict, now: datetime) -> dict:
    fallback = None
    clamped = False
    anchor = row["age_floor_since"]
    if row["ats_type"] == "workday":
        # A restore is not another observation. Only an explicit lower bound
        # advances from its anchor in compute_ghost_xray.
        parsed = parse_workday_posted_on(row["posted_at"], now=now)
        fallback, clamped = parsed.age_days_fallback, parsed.age_clamped
    signal = compute_ghost_xray(row["first_published_seen"], row["last_updated_seen"], anchor,
                                prev_repost_count=row["repost_count"], age_days_fallback=fallback,
                                age_clamped=bool(anchor) and clamped, seen_since=row["first_seen_at"],
                                seen_until=row["last_seen_at"], now=now)
    floor = anchor if clamped else row["first_seen_at"] if signal["seen_floor"] else ""
    return {**{k: row[k] for k in _OBSERVED}, **{k: signal[k] for k in _SIGNALS},
            "first_published_at": signal["first_published_at"], "updated_at": signal["updated_at"],
            "age_days": signal["days_open"], "age_floor_since": floor}


def _merge(job: dict, old: dict, pred: dict | None, now: datetime) -> tuple[dict, dict]:
    stamp = _stamp(now)
    row = {k: job[k] for k in _FIELDS}
    published = [dt for raw in (old.get("first_published_seen"), job["first_published_at"])
                 if (dt := parse_iso_datetime(raw)) and dt <= now]
    previous, update = (parse_iso_datetime(raw) for raw in (old.get("last_updated_seen"), job["updated_at"]))
    if update and update > now:
        update = None
    advanced = bool(update and previous and update - previous >= timedelta(days=1))
    latest = max(filter(None, (previous, update)), default=None)
    row.update(
        # A cold owner cannot see a closed row in its local index. The durable native
        # ID still owns the key used by saved roles, inbox and email deduplication.
        job_hash=old.get("job_hash") or job["job_hash"],
        first_seen_at=old.get("first_seen_at") or job["first_seen_at"], last_seen_at=stamp, disappeared_at=None,
        reappearance_count=old.get("reappearance_count", 0) + int(bool(old.get("disappeared_at"))),
        first_published_seen=_stamp(min(published)) if published else "",
        age_floor_since=(old.get("age_floor_since") if parse_workday_posted_on(old.get("posted_at")).age_clamped else "")
        or job["age_floor_since"] if job["age_floor_since"] and not published else "",
        last_updated_seen=_stamp(latest) if latest else "",
        updated_at_changes=old.get("updated_at_changes", 0) + int(advanced),
        lineage_first_seen_at=(pred["lineage_first_seen_at"] or pred["first_seen_at"]) if pred else old.get("lineage_first_seen_at"),
        lineage_repost_count=pred["lineage_repost_count"] + 1 if pred else old.get("lineage_repost_count", 0),
        superseded_by_external_id=old.get("superseded_by_external_id"),
        repost_count=max(old.get("repost_count", 0), job["repost_count"]),
    )
    evidence = _evidence(row, now)
    # Keep a public priority in step with the date signal that history re-derived.
    fit = {k: job[k] for k in _SCORE} | rescore_public_job(job, evidence)
    evidence.update(fit)
    row.update({k: evidence[k] for k in _SIGNALS}, age_floor_since=evidence["age_floor_since"], **fit)
    return row, evidence


@contextmanager
def _mirror(connection: sqlite3.Connection | None):
    if connection is not None:
        yield connection
    else:
        with closing(get_conn()) as conn, conn:
            conn.execute("BEGIN")
            yield conn


def _restore_boards(conn: sqlite3.Connection, boards: list[dict]) -> None:
    conn.executemany("UPDATE companies SET health_ok=:health_ok, truncated=:truncated, check_status=:check_status,"
                     " last_checked_at=NULLIF(:last_checked_at,''), jobs_found=:jobs_found,fail_streak=:fail_streak"
                     " WHERE slug=:company_slug AND ats_type=:ats_type AND ats_slug=:ats_slug", boards)


def sync_board_batch_to_history(db: Database, batch: list, connection: sqlite3.Connection | None = None,
                                transaction: Tx | None = None, *, now: datetime | None = None) -> int:
    """Persist one batch, optionally as part of a single multi-board publication."""
    if not batch:
        return 0
    now = now or datetime.now(UTC)
    names = {b["name"]: (ok, bool(b.get("truncated")), verified_prefix(b, rows)) for b, rows, ok in batch}
    sources = {b["name"]: b for b, _, _ in batch}
    slots = ",".join("?" for _ in names)
    jobs = defaultdict(dict)
    with _mirror(connection) as conn:
        boards = [dict(r) for r in conn.execute(
            f"SELECT ats_type,slug AS company_slug,name AS company_name,ats_slug,last_checked_at,"
            f"health_ok,truncated,fail_streak,jobs_found,check_status FROM companies WHERE name IN ({slots})", tuple(names))]
        for r in conn.execute(f"SELECT j.*,c.slug AS company_slug FROM jobs j JOIN companies c ON c.name=j.company_name "
                              f"WHERE j.company_name IN ({slots}) AND j.status='NEW' AND j.is_synthetic=0 "
                              "AND j.external_job_id<>'' AND j.last_seen_at=c.last_checked_at "
                              "AND (c.ats_type NOT IN ('workday','smartrecruiters') OR c.truncated=0 OR j.window_seen=1)", tuple(names)):
            jobs[r["company_slug"]][r["external_job_id"]] = dict(r)
    slugs = [b["company_slug"] for b in boards]
    if not slugs:
        return 0
    where = "company_slug IN (" + ",".join("?" for _ in slugs) + ")"
    changes, mirrors, states, known = {}, [], [], []
    restored = []
    rekeys = []
    with nullcontext(transaction) if transaction is not None else db.tx() as tx:
        tx.advisory_lock(_LOCK)
        prior = {(r["ats_type"], r["company_slug"]): r for r in tx.all("SELECT * FROM board_crawl_state WHERE " + where, slugs)}
        existing = defaultdict(dict)
        # Historical rows outside the matching window only matter for a returning native ID.
        cutoff = _stamp(now - timedelta(days=90))
        for row in tx.all("SELECT * FROM job_observations WHERE " + where
                          + " AND (disappeared_at IS NULL OR disappeared_at>=?)", [*slugs, cutoff]):
            existing[row["ats_type"], row["company_slug"]][row["external_job_id"]] = row
        missing = [ext for b in boards for ext in jobs[b["company_slug"]]
                   if ext not in existing[b["ats_type"], b["company_slug"]]]
        for pos in range(0, len(missing), 750):
            ids = missing[pos:pos+750]
            params = ",".join("?" for _ in ids)
            for row in tx.all("SELECT * FROM job_observations WHERE " + where
                              + f" AND disappeared_at<? AND external_job_id IN ({params})", [*slugs, cutoff, *ids]):
                existing[row["ats_type"], row["company_slug"]][row["external_job_id"]] = row
        for board in boards:
            slug = board["company_slug"]
            key = (board["ats_type"], slug)
            ok, truncated, prefix = names[board["company_name"]]
            stamp = board["last_checked_at"]
            checked = parse_iso_datetime(stamp)
            before = prior.get(key, {})
            if board["check_status"] in ("skipped", "link_only"):
                # A cold mirror can lack even the attempt metadata for an expired board.
                # v7 requires text; an empty value means no attempt, never a fabricated date.
                if before:
                    if before["ats_slug"] != board["ats_slug"] or before["last_checked_at"] > _stamp(now):
                        raise ValueError("Cannot restore a different or future board check")
                    board.update(truncated=before["truncated"], jobs_found=before["jobs_found"],
                                 fail_streak=before["fail_streak"])
                board.update(health_ok=0, last_checked_at=before.get("last_checked_at", stamp or ""),
                             last_ok_at=before.get("last_ok_at"))
                states.append(board)
                restored.append(board)
                continue
            if not checked or before.get("last_checked_at", "") > stamp:
                if transaction is not None and before:
                    raise ValueError("Cannot publish an older board check")
                continue
            complete = ok and not truncated and board["health_ok"] and not board["truncated"]
            if not complete:
                board["health_ok"] = 0
            board.update(last_checked_at=stamp, last_ok_at=stamp if complete else before.get("last_ok_at"))
            states.append(board)
            # Even on terminal error, persist just the verified window members, never disappearances or lineage.
            if not complete and not ((ok or prefix) and truncated and board["ats_type"] in ("workday", "smartrecruiters")):
                continue
            records, seen = existing[key], jobs[slug]
            candidates = defaultdict(list)
            for ext, old in records.items():
                if not complete or ext in seen:
                    continue
                if not old["disappeared_at"]:
                    old["disappeared_at"] = stamp
                    changes[key, ext] = old
                if not old["superseded_by_external_id"] and old["disappeared_at"] >= cutoff:
                    candidates[old["title_location_hash"]].append(old)
            for group in candidates.values():
                group.sort(key=lambda r: (r["disappeared_at"], r["external_job_id"]))
            for ext, job in sorted(seen.items()):
                old = records.get(ext, {})
                group = candidates[job["title_location_hash"]]
                pred = group.pop() if not old and group else None
                if pred:
                    pred["superseded_by_external_id"] = ext
                    changes[key, pred["external_job_id"]] = pred
                row, evidence = _merge(job, old, pred, checked)
                if row["job_hash"] != job["job_hash"]:
                    rekeys.append((row["job_hash"], job["job_hash"], ext))
                if old and job["is_new_this_run"]:
                    # A cold owner might never have mirrored this retained observation.
                    known.append((job["job_hash"],))
                # Only a complete board can stand in for an unchanged listing's heartbeat on restore.
                if (not old or old["last_seen_at"] <= _stamp(checked - timedelta(days=1))
                        or any(old[k] != value for k, value in row.items() if not complete or k != "last_seen_at")):
                    changes[key, ext] = row
                if any(job[k] != evidence[k] for k in (*_MIRROR, *_SCORE)):
                    mirrors.append((*[evidence[k] for k in (*_MIRROR, *_SCORE)], job["job_hash"]))
        refresh = []
        for state in states:
            source = sources[state["company_name"]]
            until = source.get("_cooldown_until")
            refresh.append(dict(ats_type=state["ats_type"], company_slug=state["company_slug"],
                                ats_slug=state["ats_slug"], last_checked_at=state["last_checked_at"],
                                check_status=state["check_status"], cooldown_until=until,
                                recovery_pending=int(bool(until and state["check_status"] == "skipped"
                                                          and not source.get("_catch_up"))),
                                sweep_at=source.get("_sweep_at")))
        _upsert(tx, "board_crawl_state", [{k: v for k, v in b.items() if k != "check_status"} for b in states],
                ("ats_type", "company_slug"))
        _upsert(tx, "board_refresh_v1", refresh, ("ats_type", "company_slug"))
        _upsert(tx, "job_observations", list(changes.values()), ("ats_type", "company_slug", "external_job_id"))
    if mirrors or known or restored or rekeys:
        with _mirror(connection) as conn:
            _restore_boards(conn, restored)
            conn.executemany("UPDATE jobs SET " + ",".join(f"{k}=?" for k in (*_MIRROR, *_SCORE)) + " WHERE job_hash=?", mirrors)
            conn.executemany("UPDATE jobs SET is_new_this_run=0 WHERE job_hash=?", known)
            conn.executemany("UPDATE jobs SET job_hash=? WHERE job_hash=? AND external_job_id=?", rekeys)
    return len(changes)


def _cache_metrics(conn, rows: list[dict], now: datetime, closes: list[dict]) -> None:
    grouped = defaultdict(list)
    for r in rows:
        if r["health_ok"] and not r["truncated"]:
            grouped[r["company_slug"]].append(r)
    cache = []
    for slug, series in grouped.items():
        latest = series[-1]
        old = next((r for r in series if r["day"] == (now - timedelta(days=30)).date().isoformat()), None)
        delta = (round(latest["ghost_rate_pct"] - old["ghost_rate_pct"], 1)
                 if old and old["active_roles"] and latest["active_roles"] and latest["day"] == _stamp(now)[:10] else None)
        points = [[r["day"], r["ghost_rate_pct"], r["active_roles"]] for r in series[-30:] if r["active_roles"] and r != old]
        cache.append((slug, latest["median_time_to_close_days"], latest["closed_90d_count"], delta,
                      latest["new_7d_count"], latest["closed_7d_count"], latest["weekly_velocity_net"],
                      latest["silent_repost_count"], json.dumps(points), latest["day"]))
    conn.execute("DELETE FROM company_history_cache")
    conn.executemany("INSERT INTO company_history_cache VALUES (?,?,?,?,?,?,?,?,?,?)", cache)
    samples = defaultdict(list)
    for r in closes:
        duration = (datetime.fromisoformat(r["disappeared_at"]) - datetime.fromisoformat(r["first_seen_at"])).total_seconds()
        if duration >= 0:
            samples[r["ats_type"]].append(duration / 86400)
            samples["all"].append(duration / 86400)
    conn.execute("DELETE FROM history_close_stats")
    conn.executemany("INSERT INTO history_close_stats VALUES (?,?,?)",
                     [(k, round(statistics.median(v), 1), len(v)) for k, v in samples.items() if len(v) >= 5])


def _daily_rows(tx: Tx, now: datetime) -> list[dict]:
    return tx.all("SELECT * FROM company_daily_metrics WHERE day>=? AND day<=? ORDER BY day",
                  ((now - timedelta(days=30)).date().isoformat(), now.date().isoformat()))


def _closes(tx: Tx, now: datetime) -> list[dict]:
    return tx.all("SELECT j.ats_type, j.first_seen_at,j.disappeared_at FROM job_observations j "
                  "JOIN board_crawl_state b ON b.company_slug=j.company_slug AND b.ats_type=j.ats_type "
                  "WHERE b.health_ok=1 AND b.truncated=0 AND j.disappeared_at BETWEEN ? AND ?",
                  (_stamp(now - timedelta(days=90)), _stamp(now)))


def compute_and_store_daily_metrics(db: Database, connection: sqlite3.Connection | None = None,
                                    transaction: Tx | None = None, *, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    week = _stamp(now - timedelta(days=7))
    with nullcontext(transaction) if transaction is not None else db.tx() as tx:
        tx.advisory_lock(_LOCK)
        boards = tx.all("SELECT * FROM board_crawl_state WHERE health_ok=1 AND truncated=0 AND last_checked_at BETWEEN ? AND ?",
                        (_stamp(now - timedelta(hours=6)), _stamp(now)))
        grouped = defaultdict(list)
        for r in tx.all("SELECT company_slug,ats_type,first_seen_at,disappeared_at,days_open,freshness_tier,"
                        "reappearance_count,lineage_repost_count,age_floor_since FROM job_observations "
                        "WHERE disappeared_at IS NULL OR disappeared_at>=?", (_stamp(now - timedelta(days=90)),)):
            grouped[r["ats_type"], r["company_slug"]].append(r)
        metrics = []
        for b in boards:
            rows = grouped[b["ats_type"], b["company_slug"]]
            active = [r for r in rows if not r["disappeared_at"]]
            closed = [r for r in rows if r["disappeared_at"]]
            durations = [(datetime.fromisoformat(r["disappeared_at"]) - datetime.fromisoformat(r["first_seen_at"])).total_seconds()
                         / 86400 for r in closed if r["disappeared_at"] >= r["first_seen_at"]]
            counts = Counter(r["freshness_tier"] for r in active)
            ages = [r["days_open"] for r in active if r["days_open"] is not None]
            dated = [r["days_open"] for r in active if r["days_open"] is not None and not r["age_floor_since"]]
            fresh = [r["days_open"] for r in active if r["freshness_tier"] in ("FRESH", "ACTIVE")
                     and r["days_open"] is not None and not r["age_floor_since"]]
            new = sum(r["first_seen_at"] >= week for r in rows)
            gone = sum(r["disappeared_at"] >= week for r in closed)
            stale = sum(age > 45 for age in ages)
            metrics.append(dict(day=_stamp(now)[:10], company_slug=b["company_slug"], company_name=b["company_name"],
                                ats_type=b["ats_type"], active_roles=len(active), fresh_72h_count=sum(age <= 3 for age in fresh),
                                fresh_7d_count=sum(age <= 7 for age in fresh), active_tier_count=counts["ACTIVE"],
                                aging_count=counts["AGING"], ghost_count=counts["GHOST"], stale_over45_count=stale,
                                refreshed_under45_count=counts["GHOST"] - stale,
                                ghost_rate_pct=round(100 * counts["GHOST"] / len(active), 1) if active else 0.0,
                                median_days_open=statistics.median(dated) if dated else None,
                                median_time_to_close_days=round(statistics.median(durations), 1) if len(durations) >= 5 else None,
                                closed_90d_count=len(durations), new_7d_count=new, closed_7d_count=gone, weekly_velocity_net=new-gone,
                                silent_repost_count=sum(bool(r["reappearance_count"] or r["lineage_repost_count"]) for r in active),
                                health_ok=1, truncated=0))
        _upsert(tx, "company_daily_metrics", metrics, ("day", "company_slug"))
        daily = _daily_rows(tx, now)
        closes = _closes(tx, now)
    with _mirror(connection) as conn:
        _cache_metrics(conn, daily, now, closes)


def limit_retained(conn: sqlite3.Connection, now: datetime) -> str | None:
    """A missed check cannot close a role, but a warm mirror must honor the same 72h limit as a cold one."""
    retained = ("status='NEW' AND is_synthetic=0 AND inventory_visible=1 AND company_name IN "
                "(SELECT name FROM companies WHERE health_ok=0 OR truncated=1 OR fail_streak>0)")
    conn.execute(f"UPDATE jobs SET inventory_visible=0, is_new_this_run=0 WHERE {retained} AND last_seen_at<?",
                 (_stamp(now - timedelta(hours=72)),))
    return conn.execute(f"SELECT MIN(last_seen_at) FROM jobs WHERE {retained}").fetchone()[0]


def hydrate_sqlite_from_history(db: Database, *, now: datetime | None = None,
                                follow: bool = False, startup: bool = False) -> float | None:
    """Restore matching public boards. Only a committed revision can replace a warm index."""
    from . import inventory, seo
    from .live_index import LIVE_INDEX_STATE, adopt_coverage

    now = now or datetime.now(UTC)
    with closing(get_conn()) as conn:
        warm = conn.execute("SELECT 1 FROM jobs WHERE status='NEW' AND is_synthetic=0 LIMIT 1").fetchone()
        if warm and not follow:
            return None
        version = None
        rechecking = False
        retired = []
        with db.read_tx() as tx:
            if db.postgres:
                tx.run("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            if follow:
                version = inventory.current(tx, now=now)
                previous = LIVE_INDEX_STATE["inventory"]
                if version["revision"] < previous["revision"]:
                    raise ValueError("History revision moved backwards")
                if not version["revision"] and (warm or not startup):
                    inventory.unavailable()
                    return None
                if not startup and version["revision"] == previous["revision"]:
                    if any(version[k] != previous.get(k) for k in ("last_successful_check_at", "failed_boards", "coverage")):
                        raise ValueError("Source state changed without a publication")
                    if not version["synchronized"]:
                        inventory.unavailable()
                        return None
                    # After an interrupted poll, revalidate membership and render before restoring trust.
                    if LIVE_INDEX_STATE.get("last_error") != inventory.SYNC_FAILED:
                        return None
                    rechecking = True
            catalog = {(r["ats_type"], r["slug"]): r for r in conn.execute(
                "SELECT name,slug,ats_type,ats_slug,tier,last_checked_at,check_status FROM companies")}
            states = {}
            failed = []
            for b in tx.all(BOARD_STATES):
                key = b["ats_type"], b["company_slug"]
                if key not in catalog or catalog[key]["ats_slug"] != b["ats_slug"]:
                    continue
                if follow and (catalog[key]["last_checked_at"] or "") > b["last_checked_at"]:
                    raise ValueError("History predates the local board")
                if catalog[key]["check_status"] == "link_only":
                    b.update(check_status="link_only", health_ok=0)
                recent = b["last_checked_at"] if b["truncated"] and b["ats_type"] in ("workday", "smartrecruiters") else b["last_ok_at"]
                if recent and _stamp(now - timedelta(hours=72)) <= recent <= b["last_checked_at"] <= _stamp(now):
                    states[key] = b
                elif follow and (b["fail_streak"] or b["check_status"] in ("skipped", "link_only")) and b["last_checked_at"] <= _stamp(now):
                    failed.append(b)
            if not states and not failed:
                if follow:
                    LIVE_INDEX_STATE["inventory"] = {**version, "synchronized": False}
                return None
            active = tx.all("SELECT * FROM job_observations WHERE disappeared_at IS NULL")
            if follow and warm:
                # Match the durable identity even if an older writer changed a title-derived hash.
                retired = [(row["ats_type"], catalog[row["ats_type"], row["company_slug"]]["name"],
                            row["external_job_id"]) for row in tx.all(
                    "SELECT external_job_id,ats_type,company_slug FROM job_observations WHERE disappeared_at IS NOT NULL")
                    if (row["ats_type"], row["company_slug"]) in states]
            daily = _daily_rows(tx, now)
            closes = _closes(tx, now)
        # Partial sync writes each positive's timestamp. Count the raw matches before
        # applying a coalesced complete heartbeat, which is not evidence of window membership.
        matches = Counter((r["ats_type"], r["company_slug"], r["last_seen_at"]) for r in active
                          if r["ats_type"] in ("workday", "smartrecruiters"))
        rows = []
        for r in active:
            key = r["ats_type"], r["company_slug"]
            state = states.get(key)
            if not state or not _safe_http_url(r["url"]):
                continue
            r["window_seen"] = 0
            if state["truncated"] and r["ats_type"] in ("workday", "smartrecruiters"):
                if state["check_status"] in ("partial", "partial_error") and r["last_seen_at"] == state["last_checked_at"]:
                    count = matches[*key, r["last_seen_at"]]
                    r["window_seen"] = 1 if count == state["jobs_found"] else None
                # An earlier complete check covered every still-active ID then, unlike the later sample.
                last_full = state["last_ok_at"]
                if last_full and r["last_seen_at"] < last_full <= state["last_checked_at"]:
                    r["last_seen_at"] = last_full
                if r["last_seen_at"] < _stamp(now - timedelta(hours=72)):
                    continue
            else:
                r["last_seen_at"] = state["last_ok_at"]
            evidence = _evidence(r, now)
            # The stored priority was scored at the crawl; follow the restored date signal.
            r.update(evidence, **rescore_public_job({**r, "tier": catalog[key]["tier"]}, evidence),
                     tier=catalog[key]["tier"], company_name=catalog[key]["name"], status="NEW", is_new_this_run=0)
            rows.append(r)
        if version and version["revision"]:
            sizes = Counter((r["ats_type"], r["company_slug"]) for r in rows)
            if any(b["health_ok"] and sizes[key] != b["jobs_found"] for key, b in states.items()):
                raise ValueError("Incomplete durable inventory")
        if not rows and not (version and version["revision"]):
            return None
        cols = [k for k in _FIELDS if k != "company_slug"] + [*_MIRROR, "tier", "last_seen_at", "status", "is_new_this_run", "window_seen"]
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not warm and conn.execute("SELECT 1 FROM jobs WHERE status='NEW' AND is_synthetic=0 LIMIT 1").fetchone():
                return None
            conn.executemany("UPDATE jobs SET status='CLOSED', is_new_this_run=0 WHERE ats_type=? AND company_name=?"
                             " AND external_job_id=? AND status='NEW' AND is_synthetic=0", retired)
            if warm and version and version["revision"]:
                # A v7 owner could publish a partial listing only to its own cache. Do not
                # let a later complete (possibly empty) snapshot verify such an orphan.
                complete = {(b["ats_type"], catalog[key]["name"]) for key, b in states.items()
                            if b["check_status"] == "complete"}
                membership = {(r["ats_type"], r["company_name"], r["external_job_id"]): r["job_hash"] for r in rows}
                obsolete = []
                for item in conn.execute("SELECT ats_type,company_name,external_job_id,job_hash FROM jobs"
                                         " WHERE status='NEW' AND inventory_visible=1 AND is_synthetic=0"):
                    identity = item["ats_type"], item["company_name"], item["external_job_id"]
                    if ((identity[:2] in complete or identity in membership)
                            and membership.get(identity) != item["job_hash"]):
                        obsolete.append((item["job_hash"],))
                conn.executemany("UPDATE jobs SET inventory_visible=0, is_new_this_run=0 WHERE job_hash=?", obsolete)
                del membership, obsolete
            _restore_boards(conn, [*states.values(), *failed])
            for b in failed:
                conn.execute("UPDATE jobs SET is_new_this_run=0 WHERE company_name=? AND is_new_this_run=1",
                             (b["company_name"],))
            updates = [k for k in cols if k != "job_hash" and not (rechecking and k == "is_new_this_run")]
            conn.executemany(f"INSERT INTO jobs ({','.join(cols)}) VALUES ({','.join(':'+k for k in cols)})"
                             " ON CONFLICT(job_hash) DO UPDATE SET inventory_visible=1,"
                             + ",".join(f"{k}=excluded.{k}" for k in updates), rows)
            if version and version["revision"]:
                version["oldest_incomplete_at"] = limit_retained(conn, now)
                if any(r["window_seen"] is None for r in rows):
                    version["synchronized"] = False
            _cache_metrics(conn, daily, now, closes)
            last = version.get("last_sweep_at") if version else None
            if not rechecking and not last:
                last = max((r["last_seen_at"] for r in rows), default=max(s["last_checked_at"] for s in [*states.values(), *failed]))
            if version is not None:
                # The next snapshot reads the mirror. Don't keep the hydrated rows alive alongside both snapshots.
                del active, rows, matches, retired, daily, closes
                seo.publish_snapshot(conn, seo.build_seo_snapshot(conn), version)
                if rechecking:
                    LIVE_INDEX_STATE["last_error"] = None
                else:
                    adopt_coverage(version)
        if rechecking:
            return None  # No new publication: leave the next scheduled crawl in place.
        return (now - datetime.fromisoformat(last)).total_seconds() if last else None


def lookup_job_history(ats: str, slug: str, external_id: str) -> dict | None:
    if not get_history_db():
        return None
    with closing(get_conn()) as conn:
        row = conn.execute(
            """SELECT j.first_seen_at,j.lineage_first_seen_at,j.reappearance_count,j.lineage_repost_count,
               j.updated_at_changes,h.median_time_to_close_days AS company_median_close_days,
               h.closed_90d_count AS company_closed_90d_count
               FROM companies c JOIN jobs j ON j.company_name=c.name
               LEFT JOIN company_history_cache h ON c.slug=h.company_slug
               WHERE j.is_synthetic=0 AND j.ats_type=? AND lower(c.ats_slug)=? AND j.external_job_id=?
               ORDER BY j.last_seen_at DESC LIMIT 1""", (ats, slug.lower(), external_id)).fetchone()
    if not row:
        return None
    result = dict(row)
    first = parse_iso_datetime(row["lineage_first_seen_at"] or row["first_seen_at"])
    if not first or first > datetime.now(UTC):
        return None
    result["observed_days"] = (datetime.now(UTC) - first).days
    return result
